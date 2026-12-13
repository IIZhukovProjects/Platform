"""Bounded native PostgreSQL browser. No administrative credentials or SQL interpolation."""

import base64
from datetime import date, datetime, time as daytime
from decimal import Decimal
import ipaddress
import json
import math
import socket
import threading
from uuid import UUID
import psycopg
from psycopg import sql
from platform_backend.common.errors import DomainError
from .traced_drivers import connect_postgres


def value(item):
    if isinstance(item, float) and not math.isfinite(item):
        return str(item)
    if isinstance(item, bytes):
        return {"type": "bytes", "base64": base64.b64encode(item).decode()}
    if isinstance(item, (Decimal, int)) and not isinstance(item, bool):
        return str(item)
    if isinstance(item, (date, datetime, daytime, UUID)):
        return str(item)
    if isinstance(item, list):
        return [value(v) for v in item]
    if isinstance(item, dict):
        return {k: value(v) for k, v in item.items()}
    return item


class PostgreSQLBrowser:
    def __init__(self, allowed_networks):
        self.networks = [
            ipaddress.ip_network(n.strip())
            for n in allowed_networks.split(",")
            if n.strip()
        ]

    def _address(self, host, port):
        addresses = sorted(
            {
                item[4][0]
                for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            }
        )
        if not addresses or any(
            not any(ipaddress.ip_address(a) in n for n in self.networks)
            for a in addresses
        ):
            raise DomainError(
                "forbidden",
                "Database endpoint is outside PLATFORM_DATA_ALLOWED_NETWORKS",
            )
        return addresses[0]

    def execute(self, connection, resource, credential, action, request, cancelled):
        try:
            credentials = json.loads(credential)
            if set(credentials) != {"user", "password"} or not all(
                isinstance(v, str) and v for v in credentials.values()
            ):
                raise ValueError()
        except (ValueError, TypeError):
            raise DomainError(
                "invalid_input",
                "Credential must contain user and password JSON strings",
            ) from None
        hosts = [connection.host, *connection.fallbackHosts]
        addresses = [self._address(host, connection.port) for host in hosts]
        address = ",".join(addresses)
        write = bool(request.get("write")) or action == "mutations"
        if connection.purpose != ("browsing-write" if write else "browsing-read"):
            raise DomainError(
                "forbidden", "Connection purpose does not permit this operation"
            )
        done = threading.Event()
        conn = connect_postgres(
            host=",".join(hosts),
            hostaddr=address,
            port=connection.port,
            dbname=resource.name,
            user=credentials["user"],
            password=credentials["password"],
            sslmode=connection.tlsMode,
            connect_timeout=5,
            application_name="platform-data-access",
            autocommit=True,
        )

        def watch():
            while not done.wait(0.1):
                if cancelled.is_set():
                    try:
                        conn.cancel()
                    except Exception:
                        pass
                    return

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            # Validate the session account before opening a user transaction.
            flags = conn.execute(
                """SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls,
                          EXISTS (
                              SELECT 1 FROM pg_roles r
                              WHERE r.rolname <> current_user
                                AND pg_has_role(current_user, r.oid, 'MEMBER')
                                AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb
                                     OR r.rolreplication OR r.rolbypassrls
                                     OR r.rolname IN ('pg_read_server_files', 'pg_write_server_files',
                                                      'pg_execute_server_program'))
                          )
                   FROM pg_roles WHERE rolname = current_user"""
            ).fetchone()
            if not flags or any(flags[:5]):
                raise DomainError(
                    "forbidden",
                    "Use a restricted database role, not an administrative account",
                )
            if flags[5]:
                raise DomainError(
                    "forbidden", "Database role inherits administrative privileges"
                )
            with conn.transaction():
                conn.execute(
                    "SET TRANSACTION READ WRITE"
                    if write
                    else "SET TRANSACTION READ ONLY"
                )
                conn.execute(
                    """SELECT set_config('statement_timeout', %s, true),
                              set_config('lock_timeout', '3000', true),
                              set_config('idle_in_transaction_session_timeout', '35000', true)""",
                    (str(request.get("timeoutMs", 30000)),),
                )
                if cancelled.is_set():
                    raise DomainError("conflict", "Operation cancelled")
                if action == "introspect":
                    result = self._introspect(conn, tables_only=request.get("tablesOnly", False))
                elif action == "rows":
                    result = self._rows(conn, request)
                elif action == "mutations":
                    result = self._mutations(conn, request)
                elif action == "query":
                    result = self._query(conn, request)
                else:
                    raise DomainError(
                        "invalid_input", "Unsupported PostgreSQL operation"
                    )
                if cancelled.is_set():
                    raise DomainError("conflict", "Operation cancelled before commit")
                if len(json.dumps(result).encode()) > 10 * 1024 * 1024:
                    raise DomainError(
                        "invalid_input", "Result exceeds 10 MiB; narrow the selection"
                    )
                return result
        except psycopg.Error as exc:
            # SQL exceptions may echo values. Detailed DB error text is never a public result.
            if action == "query":
                messages = {
                    "42601": "Синтаксическая ошибка SQL",
                    "42P01": "Таблица или представление не найдены",
                    "42703": "Столбец не найден",
                    "42501": "Недостаточно прав для запроса",
                    "25006": "В режиме чтения можно выполнять только запросы на чтение",
                    "57014": "Запрос остановлен или превысил лимит времени",
                }
                if message := messages.get(exc.sqlstate):
                    position = str(exc.diag.statement_position or "")
                    if position.isdecimal():
                        message += f" (позиция {position})"
                    raise DomainError("invalid_input", message) from None
            raise DomainError(
                "upstream_unavailable", "Database rejected or interrupted the operation"
            ) from None
        finally:
            done.set()
            watcher.join(timeout=1)
            conn.close()

    def _collect(self, cursor, limit):
        columns = [
            {"name": c.name, "typeOid": c.type_code} for c in cursor.description or []
        ]
        rows, size, truncated = [], 0, False
        for row in cursor:
            if len(rows) >= limit:
                truncated = True
                break
            encoded = [value(v) for v in row]
            size += len(json.dumps(encoded).encode())
            if size > 10 * 1024 * 1024:
                truncated = True
                break
            rows.append(encoded)
        return {
            "columns": columns,
            "rows": rows,
            "truncated": truncated,
            "rowCount": len(rows),
        }

    def _query(self, conn, request):
        if request["write"]:
            with conn.cursor() as cursor:
                cursor.execute(
                    request["sql"], request.get("params") or None, prepare=True
                )
                tag = cursor.statusmessage.split(" ", 1)[0]
                if tag not in {"INSERT", "UPDATE", "DELETE", "MERGE"}:
                    raise DomainError(
                        "forbidden",
                        "Write SQL supports a single DML statement; DDL and session commands are disabled",
                    )
                result = (
                    self._collect(cursor, request["limit"])
                    if cursor.description
                    else {"columns": [], "rows": [], "truncated": False, "rowCount": 0}
                )
                return {**result, "affectedRows": cursor.rowcount}
        # Named cursor streams the result instead of buffering an unbounded SELECT in libpq.
        with conn.cursor(name="platform_query") as cursor:
            cursor.itersize = 100
            cursor.execute(request["sql"], request.get("params") or None)
            return self._collect(cursor, request["limit"])

    def _introspect(self, conn, *, tables_only=False):
        if tables_only:
            rows = conn.execute(
                "SELECT table_schema, table_name, table_type FROM information_schema.tables "
                "WHERE table_schema NOT IN ('pg_catalog','information_schema') "
                "ORDER BY table_schema,table_name LIMIT 1001"
            ).fetchall()
            return {
                "columns": [{"name": name} for name in ("schema", "table", "tableType")],
                "rows": rows[:1000], "truncated": len(rows) > 1000,
            }
        rows = conn.execute(
            "SELECT table_schema, table_name, column_name, data_type, is_nullable, ordinal_position FROM information_schema.columns WHERE table_schema NOT IN ('pg_catalog','information_schema') ORDER BY table_schema,table_name,ordinal_position LIMIT 1001"
        ).fetchall()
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
            "rows": [[value(v) for v in r] for r in rows[:1000]],
            "truncated": len(rows) > 1000,
        }

    def _primary_key(self, conn, schema, table):
        return [
            r[0]
            for r in conn.execute(
                "SELECT a.attname FROM pg_index i JOIN pg_class c ON c.oid=i.indrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "JOIN unnest(i.indkey) WITH ORDINALITY AS k(attnum,ord) ON k.ord<=i.indnkeyatts "
                "JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.attnum "
                "WHERE n.nspname=%s AND c.relname=%s AND i.indisprimary ORDER BY k.ord",
                (schema, table),
            ).fetchall()
        ]

    def _rows(self, conn, request):
        keys = self._primary_key(conn, request["schema"], request["table"])
        filters, params = [], []
        for key, val in request["filters"].items():
            filters.append(
                sql.SQL("{} IS NOT DISTINCT FROM %s").format(sql.Identifier(key))
            )
            params.append(val)
        after = request.get("after")
        if after is not None:
            if not keys or set(after) != set(keys):
                raise DomainError(
                    "invalid_input", "Cursor must contain all primary-key columns"
                )
            filters.append(
                sql.SQL("({}) > ({})").format(
                    sql.SQL(",").join(map(sql.Identifier, keys)),
                    sql.SQL(",").join(sql.Placeholder() for _ in keys),
                )
            )
            for name in keys:
                item = after[name]
                if isinstance(item, dict):
                    if set(item) != {'type', 'base64'} or item['type'] != 'bytes':
                        raise DomainError('invalid_input', 'Unsupported primary-key cursor value')
                    try:
                        item = base64.b64decode(item['base64'], validate=True)
                    except (ValueError, TypeError):
                        raise DomainError('invalid_input', 'Invalid binary primary-key cursor') from None
                params.append(item)
        query = sql.SQL("SELECT * FROM {}.{}").format(
            sql.Identifier(request["schema"]), sql.Identifier(request["table"])
        )
        if filters:
            query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(filters)
        if keys:
            query += sql.SQL(" ORDER BY ") + sql.SQL(",").join(
                map(sql.Identifier, keys)
            )
        query += sql.SQL(" LIMIT %s")
        params.append(request["limit"] + 1)
        with conn.cursor(name="platform_rows") as cursor:
            cursor.execute(query, params)
            result = self._collect(cursor, request["limit"])
        next_key = None
        if result["truncated"] and keys and result["rows"]:
            indices = {c["name"]: i for i, c in enumerate(result["columns"])}
            next_key = {k: result["rows"][-1][indices[k]] for k in keys}
        return {
            **result,
            "primaryKey": keys,
            "nextKey": next_key,
            "editable": bool(keys),
        }

    def _mutations(self, conn, request):
        total = 0
        for change in request["changes"]:
            table = sql.SQL("{}.{}").format(
                sql.Identifier(request["schema"]), sql.Identifier(request["table"])
            )
            values = change["values"]
            if change["operation"] == "insert":
                query = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    table,
                    sql.SQL(",").join(map(sql.Identifier, values)),
                    sql.SQL(",").join(sql.Placeholder() for _ in values),
                )
                params = list(values.values())
            else:
                keys = self._primary_key(conn, request["schema"], request["table"])
                if (
                    not keys
                    or set(change["key"]) != set(keys)
                    or not change["expected"]
                ):
                    raise DomainError(
                        "invalid_input",
                        "Changes require primary key and expected old values",
                    )
                predicate = {**change["expected"], **change["key"]}
                where = sql.SQL(" AND ").join(
                    sql.SQL("{} IS NOT DISTINCT FROM %s").format(sql.Identifier(k))
                    for k in predicate
                )
                params = list(predicate.values())
                if change["operation"] == "delete":
                    query = sql.SQL("DELETE FROM {} WHERE {}").format(table, where)
                else:
                    query = sql.SQL("UPDATE {} SET {} WHERE {}").format(
                        table,
                        sql.SQL(",").join(
                            sql.SQL("{}=%s").format(sql.Identifier(k)) for k in values
                        ),
                        where,
                    )
                    params = list(values.values()) + params
            cursor = conn.execute(query, params)
            if cursor.rowcount != 1:
                raise DomainError(
                    "conflict", "Row changed or disappeared; reload before editing"
                )
            total += cursor.rowcount
        return {"affectedRows": total}
