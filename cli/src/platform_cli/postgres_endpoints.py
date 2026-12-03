"""Prepare endpoint changes for an offline, fenced control-DB relocation.

Pure transformations only: no files, containers or database are changed here.
The coordinator must compare the original content hashes again under its
maintenance lock, retain private originals, and apply only after the promotion
barrier and catalog adoption have succeeded. Credentials never enter repr().
"""

from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network
import json
import re
from urllib.parse import parse_qsl, unquote_plus, urlsplit, urlunsplit


class EndpointError(RuntimeError):
    pass


@dataclass(frozen=True)
class ContentChange:
    before_hash: str
    after_hash: str
    content: bytes = field(repr=False)


def change(before, after):
    return ContentChange(sha256(before).hexdigest(), sha256(after).hexdigest(), after)


def endpoint(address, port):
    try:
        ip = IPv4Address(address)
        if (type(port) is not int or not 1024 <= port <= 65535
                or not any(ip in IPv4Network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))):
            raise ValueError()
    except (ValueError, TypeError):
        raise EndpointError('An explicit private IPv4 endpoint is required') from None
    return f'{ip}:{port}'


def canonical_config(raw, *, source_address, source_port, target_address, target_port):
    """Change the sole query-addressed DATABASE_URL; retain all other bytes.

    The installation uses libpq query host/port, not authority addressing.
    Ambiguous authority, multihost and duplicate-key forms require manual review.
    Preserve the encoded username/password and every unrelated URL option.
    """
    endpoint(source_address, source_port)
    endpoint(target_address, target_port)
    try:
        lines = raw.decode('utf-8').splitlines(keepends=True)
        matches = [i for i, line in enumerate(lines) if line.startswith('DATABASE_URL=')]
        if len(matches) != 1:
            raise ValueError()
        index = matches[0]
        line = lines[index]
        ending = '\r\n' if line.endswith('\r\n') else '\n' if line.endswith('\n') else ''
        url = line[len('DATABASE_URL='):len(line) - len(ending) if ending else None]
        if any(c.isspace() or ord(c) < 32 for c in url):
            raise ValueError()
        parsed = urlsplit(url)
        if (parsed.scheme not in ('postgresql', 'postgresql+psycopg') or parsed.hostname
                or parsed.port or parsed.fragment or parsed.path != '/platform'
                or urlunsplit(parsed) != url):
            raise ValueError()
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
        if len({k for k, _ in pairs}) != len(pairs):
            raise ValueError()
        query = dict(pairs)
        if (query.get('host') != source_address or query.get('port') != str(source_port)
                or any(k in query for k in ('hostaddr', 'service', 'servicefile'))):
            raise ValueError()
        parts = []
        for part in parsed.query.split('&'):
            key = unquote_plus(part.split('=', 1)[0])
            parts.append('host=' + target_address if key == 'host' else
                         'port=' + str(target_port) if key == 'port' else part)
        updated = urlunsplit(parsed._replace(query='&'.join(parts)))
        lines[index] = 'DATABASE_URL=' + updated + ending
        return change(raw, ''.join(lines).encode('utf-8'))
    except (ValueError, TypeError, UnicodeError, AttributeError):
        # Never include the rejected URL or parser exception in logs.
        raise EndpointError('Expected the single query-addressed control DATABASE_URL') from None


def compatibility_config(raw, *, source_address, source_port, target_address, target_port):
    """Retarget exactly one generated nginx stream upstream, keeping listeners.

    All other streams, notably the separate VPN state database, stay byte-identical.
    This is deliberately not a parser for arbitrary user-provided nginx syntax.
    """
    source = endpoint(source_address, source_port)
    target = endpoint(target_address, target_port)
    try:
        text = raw.decode('ascii')
        if '#' in text or 'include' in text or '${' in text:
            raise ValueError()
        pattern = r'(?<![\w])proxy_pass(\s+)' + re.escape(source) + r'(\s*;)'
        if len(re.findall(pattern, text)) != 1:
            raise ValueError()
        updated = re.sub(pattern, lambda m: 'proxy_pass' + m[1] + target + m[2], text)
        return change(raw, updated.encode('ascii'))
    except (ValueError, UnicodeError, TypeError):
        raise EndpointError('Expected exactly one generated control-DB upstream') from None


def compatibility_listener(*, address, port, target_address, target_port):
    """Keep the old primary endpoint usable by unchanged running containers.

    The coordinator must verify the old primary is stopped and restart-fenced
    before binding this listener. This config grants no permission to bind it.
    """
    listen = endpoint(address, port)
    target = endpoint(target_address, target_port)
    if listen == target:
        raise EndpointError('A compatibility listener cannot forward to itself')
    return ('worker_processes 1;\npid /tmp/nginx.pid;\nerror_log /dev/stderr warn;\n'
            'events { worker_connections 1024; }\nstream {\n'
            f' server {{ listen {listen}; proxy_connect_timeout 3s; proxy_timeout 24h; '
            f'proxy_pass {target}; }}\n}}\n').encode('ascii')


def fleet_state(raw, *, cluster_id, source_vps_address, source_mesh_address,
                source_port, target_vps_address, target_mesh_address, target_port, move_id,
                standby_hash=None):
    """Update storage metadata, preserving bootstrap topology and VPN DB state."""
    endpoint(source_mesh_address, source_port)
    endpoint(target_mesh_address, target_port)
    try:
        IPv4Address(source_vps_address)
        IPv4Address(target_vps_address)
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,95}', move_id):
            raise ValueError()
        state = json.loads(raw)
        storage = state['databaseStorage']
        current = storage['control']
        if (current['clusterId'] != cluster_id or current['host'] != source_vps_address
                or current['mesh'] != source_mesh_address or current['port'] != source_port):
            raise ValueError()
        storage['control'] = {**current, 'host': target_vps_address,
                              'mesh': target_mesh_address, 'port': target_port}
        storage['moveId'] = move_id
        standby = state.get('databaseStandby')
        if standby is not None:
            # Explicitly approve the entire original descriptor, not just its IP.
            actual_hash = sha256(json.dumps(standby, sort_keys=True,
                                           separators=(',', ':')).encode()).hexdigest()
            if (standby_hash != actual_hash or standby['standby'] != target_vps_address
                    or type(standby['port']) is not int or not 1024 <= standby['port'] <= 65535):
                raise ValueError()
            history = state.setdefault('databaseStandbyHistory', [])
            if not isinstance(history, list):
                raise ValueError()
            history.append({'descriptor': standby, 'moveId': move_id, 'state': 'promoted'})
            del state['databaseStandby']
        elif standby_hash is not None:
            raise ValueError()
        return change(raw, (json.dumps(state, indent=2) + '\n').encode())
    except (ValueError, TypeError, KeyError, AttributeError):
        raise EndpointError('Control storage or standby state requires explicit reconciliation') from None
