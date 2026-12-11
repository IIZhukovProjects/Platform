"""Transient registry authorization for digest-pinned infrastructure images."""

from ipaddress import IPv4Address
import json
import os
import re
import stat

from platform_backend.common.errors import DomainError


def _read(path, *, private):
    limit = 16384 if private else 65536
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                or (private and info.st_nlink != 1)
                or (stat.S_IMODE(info.st_mode) not in (0o400, 0o600) if private else bool(info.st_mode & 0o022))
                or info.st_size > limit):
            raise ValueError('Invalid registry file')
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Invalid registry file')
    return data


def registry_server(server):
    try:
        host, port = server.split(':')
        address = IPv4Address(host)
        if (str(address) != host or not address.is_private or address.is_loopback or address.is_link_local
                or address.is_unspecified or address.is_multicast or not port.isdecimal()
                or not 1 <= int(port) <= 65535 or port != str(int(port))):
            raise ValueError('Invalid registry server')
        return server
    except (ValueError, TypeError, AttributeError):
        raise DomainError('unavailable', 'Configure a canonical private image registry IPv4:port') from None


def bundle_registry(config, payload):
    """Credentials are outside bundle files and never enter durable job results."""
    server = getattr(config, 'image_registry', None)
    if not server:
        return None
    try:
        services = json.loads(payload.get('files', {}).get('compose.json', '{}')).get('services', {})
        images = [service.get('image', '') for service in services.values()]
        if not any(image.startswith(server + '/') for image in images):
            return None
        registry_server(server)
        if any(not re.fullmatch(r'[A-Za-z0-9.:/_-]+@sha256:[a-f0-9]{64}', image)
               for image in images if image.startswith(server + '/')):
            raise ValueError('Infrastructure images require digest pins')
        credentials = json.loads(_read(config.image_registry_credentials_file, private=True))
        if set(credentials) != {'username', 'password'} or any(
            not isinstance(credentials[key], str) or not 1 <= len(credentials[key]) <= 4096
            or any(c in credentials[key] for c in '\r\n\0') for key in credentials
        ) or ':' in credentials['username']:
            raise ValueError('Invalid registry credential')
        ca = _read(config.image_registry_ca_file, private=False).decode('ascii')
        if 'PRIVATE KEY' in ca:
            raise ValueError('Public registry CA cannot contain a private key')
        return {**credentials, 'server': server, 'caPem': ca}
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        raise DomainError('unavailable', 'Configure private infrastructure image registry access') from None
