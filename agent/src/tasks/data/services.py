"""Typed administrative operations for data services."""

import json
import re


def garage(runtime, root, action, payload):
    if payload["operation"] not in {
        "GetNodeInfo",
        "GetClusterStatus",
        "GetClusterHealth",
        "ConnectClusterNodes",
        "GetClusterLayout",
        "UpdateClusterLayout",
        "ApplyClusterLayout",
        "CreateBucket",
        "ListBuckets",
        "ImportKey",
        "GetKeyInfo",
        "ListKeys",
        "AllowBucketKey",
        "DenyBucketKey",
        "DeleteKey",
    }:
        raise ValueError("Unsupported Garage operation")
    raw = runtime.run(
        [
            "docker",
            "exec",
            "-i",
            "pd-" + root.name + "-garage",
            "/garage",
            "json-api",
            payload["operation"],
            "-",
        ],
        input=json.dumps(payload.get("body", {})).encode(),
    )
    data = json.loads(raw)
    # Generated credentials must be imported from platform, never emitted into receipts.
    for name in ("secretAccessKey", "secretKey", "adminToken"):
        if isinstance(data, dict):
            data.pop(name, None)
    return data


def sanitize_postgres(runtime, root, action, payload):
    password = payload["password"]
    if not re.fullmatch(r"[a-f0-9]{64}", password):
        raise ValueError("Invalid generated password")
    script = (
        "DO $$ DECLARE r record; BEGIN FOR r IN SELECT rolname FROM pg_roles WHERE rolcanlogin AND rolname <> 'postgres' LOOP EXECUTE format('ALTER ROLE %I NOLOGIN',r.rolname); END LOOP; END $$; ALTER ROLE postgres PASSWORD '"
        + password
        + "';"
    )
    runtime.run(
        [
            "docker",
            "exec",
            "-i",
            "--user",
            "postgres",
            "pd-" + root.name + "-postgres",
            "psql",
            "-U",
            "postgres",
            "-v",
            "ON_ERROR_STOP=1",
        ],
        input=script.encode(),
    )
    return {"sanitized": True}
