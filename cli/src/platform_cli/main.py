"""platform login; platform vpn connect; platform vps exec VPS -- COMMAND."""

import argparse
import getpass
import json
import socket
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import httpx

from .client import Client, ClientError, load, private_write
from .vpn import keys, render, tunnel


def parser():
    result = argparse.ArgumentParser(prog="platform")
    result.add_argument(
        "--config-dir", type=Path, default=Path.home() / ".config/platform/client"
    )
    sub = result.add_subparsers(dest="group", required=True)
    login = sub.add_parser("login")
    login.add_argument("--url", required=True)
    login.add_argument("--login")
    login.add_argument("--allow-insecure-http", action="store_true")
    sub.add_parser("logout")
    sub.add_parser("mcp", help="Serve Platform tools over MCP stdio")
    vpn = sub.add_parser("vpn").add_subparsers(dest="action", required=True)
    connect = vpn.add_parser("connect")
    connect.add_argument("--name", default=socket.gethostname())
    connect.add_argument("--write-config-only", action="store_true")
    vpn.add_parser("disconnect")
    vpn.add_parser("status")
    devices = vpn.add_parser("devices")
    devices.add_argument("--revoke")
    vps = sub.add_parser("vps").add_subparsers(dest="action", required=True)
    vps.add_parser("list")
    for name in ("show", "system", "agent", "configuration"):
        vps.add_parser(name).add_argument("vps")
    enrollment = vps.add_parser("enrollment")
    enrollment.add_argument("vps")
    enrollment.add_argument("--output", type=Path, required=True)
    for name in ("enrollment-prepare", "enrollment-confirm"):
        action = vps.add_parser(name)
        action.add_argument("vps")
        action.add_argument("--idempotency-key", required=True)
        if name=='enrollment-prepare':
            action.add_argument('--settings',type=Path,help='Initial package/ingress settings JSON with expectedGeneration; manual unconfirmed hosts only')
    key = vps.add_parser("initial-host-key", help="Confirm a fresh enrollment public key independently verified through provider console")
    key.add_argument("vps")
    key.add_argument("--host", required=True)
    key.add_argument("--port", type=int, default=22, choices=range(1, 65536), metavar="PORT")
    key.add_argument("--public-key", type=Path, required=True)
    key.add_argument("--fingerprint", required=True)
    key.add_argument("--revision", type=int, required=True)
    control_installer=vps.add_parser("control-installer")
    control_installer.add_argument("vps")
    control_installer.add_argument("route")
    control_installer.add_argument("node")
    control_installer.add_argument("--revision",type=int,required=True)
    control_installer.add_argument("--output",type=Path,required=True)
    command = vps.add_parser("exec")
    command.add_argument(
        "--timeout", type=int, default=60, choices=range(1, 3601), metavar="SECONDS"
    )
    command.add_argument("--no-wait", action="store_true")
    command.add_argument("vps")
    command.add_argument("argv", nargs=argparse.REMAINDER)
    for name in ("status", "logs", "cancel"):
        command = vps.add_parser(name)
        command.add_argument("vps")
        command.add_argument("command")
    audit = sub.add_parser("audit")
    audit.add_argument("--all-users", action="store_true")
    from .instance import add_commands

    add_commands(sub)
    return result


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def execute(args, client):
    if args.group == "instance":
        from .instance import execute_instance

        return execute_instance(args)
    path = args.config_dir / "credentials.json"
    if args.group == "mcp":
        try:
            from .mcp_server import create_server
        except ModuleNotFoundError as exc:
            if exc.name != "mcp":
                raise
            raise ClientError(
                "Install MCP support with python -m pip install './cli[mcp]'"
            ) from None

        create_server(path).run(transport="stdio")
        return 0
    if args.group == "login":
        client.login(
            args.url,
            args.login or input("Login: "),
            getpass.getpass("Password: "),
            args.allow_insecure_http,
        )
        private_write(path, json.dumps(client.state))
        print("Logged in. Next: platform vpn connect")
        return 0
    if args.group == "vpn" and args.action == "disconnect" and not path.exists():
        tunnel("down", args.config_dir / "platform.conf")
        return 0
    client.state = load(path)
    if args.group == "logout":
        client.request("DELETE", "/session", vpn=False)
        path.unlink()
        print("Session revoked. Local tunnel, if active: platform vpn disconnect")
        return 0
    if args.group == "vpn":
        config = args.config_dir / "platform.conf"
        if args.action == "connect":
            private, public = keys(args.config_dir / "wireguard-key.json")
            connection = client.request(
                "POST",
                "/me/vpn/devices",
                {"name": args.name, "publicKey": public},
                vpn=False,
            )
            if not args.write_config_only and client.state.get("tunnelActive"):
                tunnel("down", config)
                client.state["tunnelActive"] = False
                private_write(path, json.dumps(client.state))
            private_write(config, render(private, connection))
            client.state.update(
                apiUrl=connection["apiUrl"], deviceId=connection["device"]["id"]
            )
            private_write(path, json.dumps(client.state))
            if args.write_config_only:
                print("WireGuard config: " + str(config))
            else:
                tunnel("up", config)
                client.state["tunnelActive"] = True
                private_write(path, json.dumps(client.state))
                print("VPN connected. Next: platform vps list")
            expires = datetime.fromtimestamp(
                connection["device"]["expiresAt"], UTC
            ).isoformat()
            print("VPN lease expires at " + expires)
        elif args.action == "disconnect":
            tunnel("down", config)
            try:
                if client.state.get("deviceId"):
                    client.request(
                        "DELETE",
                        "/me/vpn/devices/" + quote(client.state["deviceId"], safe=""),
                        vpn=False,
                    )
            finally:
                client.state.pop("tunnelActive", None)
                client.state.pop("apiUrl", None)
                client.state.pop("deviceId", None)
                private_write(path, json.dumps(client.state))
        elif args.action == "devices":
            if args.revoke:
                client.request(
                    "DELETE",
                    "/me/vpn/devices/" + quote(args.revoke, safe=""),
                    vpn=False,
                )
            else:
                emit(client.request("GET", "/me/vpn/devices", vpn=False))
        else:
            emit(client.request("GET", "/me/vpn/devices", vpn=False))
        return 0
    if args.group == "audit":
        emit(
            client.request(
                "GET", "/vpn/audit-events" if args.all_users else "/me/vpn/audit-events"
            )
        )
        return 0
    if args.action == "list":
        emit(client.request("GET", "/vps"))
        return 0
    base = "/vps/" + quote(args.vps, safe="")
    if args.action in ("show", "agent", "configuration", "system"):
        suffix = {
            "show": "",
            "system": "/observations",
            "agent": "/agent",
            "configuration": "/configuration",
        }[args.action]
        emit(client.request("GET", base + suffix))
        return 0
    if args.action == "initial-host-key":
        from .enrollment import initial_key
        emit(initial_key(client, args))
        return 0
    if args.action in ("enrollment-prepare", "enrollment-confirm"):
        suffix = args.action.removeprefix("enrollment-")
        body={}
        if args.action=='enrollment-prepare' and args.settings is not None:
            from .enrollment import preparation_input
            body=preparation_input(args.settings)
        emit(client.request("POST", base + "/enrollment/" + suffix, body,
                            headers={"Idempotency-Key": args.idempotency_key}))
        return 0
    if args.action == "enrollment":
        emit(client.download_enrollment(base + "/enrollment", args.output))
        return 0
    if args.action=="control-installer":
        path=base+"/agent/control-routes/"+quote(args.route,safe="")+"/installers/"+quote(args.node,safe="")+"?revision="+str(args.revision)
        emit(client.download_control_installer(path,args.output,args.revision))
        return 0
    if args.action == "exec":
        argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        if not argv:
            raise ClientError("Specify the command after --")
        result = client.request(
            "POST", base + "/commands", {"argv": argv, "timeoutSeconds": args.timeout}
        )
        id = result["data"]["id"]
        if args.no_wait:
            print(id)
            return 0
        # Queue delays are independent from the agent's execution timeout.
        deadline = time.monotonic() + args.timeout + 120
        while time.monotonic() < deadline:
            operation = client.request("GET", "/operations/" + quote(id, safe=""))
            current = operation["entities"]["operations"][id]
            if current["status"] not in ("queued", "running"):
                if current["status"] in ("succeeded", "failed", "cancelled"):
                    cursor = 0
                    while True:
                        logs = client.request(
                            "GET",
                            base
                            + "/commands/"
                            + quote(id, safe="")
                            + "/logs?cursor="
                            + str(cursor),
                        )
                        print(logs["data"], end="")
                        if not logs["hasMore"]:
                            break
                        next_cursor = logs["nextCursor"]
                        if next_cursor <= cursor:
                            raise ClientError(
                                "Agent returned a non-advancing log cursor"
                            )
                        cursor = next_cursor
                else:
                    emit(current)
                return 0 if current["status"] == "succeeded" else 1
            time.sleep(0.5)
        raise ClientError(
            "Wait expired; command may still run. Check platform vps status "
            + args.vps
            + " "
            + id
        )
    command = base + "/commands/" + quote(args.command, safe="")
    emit(
        client.request(
            "POST" if args.action == "cancel" else "GET",
            command + {"status": "", "logs": "/logs", "cancel": "/cancel"}[args.action],
            {} if args.action == "cancel" else None,
        )
    )
    return 0


def main(argv=None):
    args = parser().parse_args(argv)
    client = Client()
    try:
        returncode = execute(args, client)
    except (ClientError, httpx.HTTPError, OSError, ValueError) as exc:
        # httpx exceptions can contain full URLs; no credentials are put in URLs.
        print(str(exc), file=sys.stderr)
        returncode = 1
    finally:
        client.close()
    raise SystemExit(returncode)


if __name__ == "__main__":
    main()
