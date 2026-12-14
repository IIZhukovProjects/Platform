"""Conservative TCP block reservations for new data placements only."""

import json
import re


START, STOP, WIDTH = 28000, 58000, 32
BASES = range(START, STOP, WIDTH)


def block(port):
    return START + (port - START) // WIDTH * WIDTH


def valid_snapshot(value):
    return (isinstance(value, list) and len(value) <= len(BASES)
            and all(type(p) is int and p in BASES for p in value)
            and sorted(set(value)) == value)


def free_blocks(host, nodes, connections):
    """Missing key means a legacy agent. An explicit null means sampling failed."""
    address = host.get("mesh_ip")
    if not address:
        return set()
    observed = json.loads(host["observation"])
    occupied = observed.get("dataPortBlocks", [])
    if not valid_snapshot(occupied):
        return set()
    blocked = set(occupied)
    labels = json.loads(host["public"]).get("labels") or {}
    # Operator reservations cover legacy agents and listeners between restarts.
    if "reservedDataPorts" in labels:
        ports = labels["reservedDataPorts"]
        if not isinstance(ports, str) or len(ports) > 2048:
            return set()
        for item in ports.split(","):
            item = item.strip()
            if not re.fullmatch(r"[0-9]{1,5}", item) or not 1 <= int(item) <= 65535:
                return set()
            blocked.add(block(int(item)))
    for node in nodes:
        if node.vpsId == host["id"] or node.address == address:
            # Even a legacy, non-aligned assignment can overlap two new blocks.
            blocked.update((block(node.port), block(node.port + WIDTH - 1)))
    for connection in connections:
        if address == connection.host or address in connection.fallbackHosts:
            blocked.add(block(connection.port))
        if connection.sentinelPort and address in connection.sentinelHosts:
            blocked.add(block(connection.sentinelPort))
    return set(BASES) - blocked
