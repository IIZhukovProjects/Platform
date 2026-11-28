"""Public user-WG direct destination profile, shared verbatim with Platform."""
import ipaddress
import re
from pydantic import BaseModel,ConfigDict,Field,field_validator

class Model(BaseModel):
    model_config=ConfigDict(extra='forbid',allow_inf_nan=False)

# Deliberately exclude special-purpose blocks, including public exceptions in
# protocol-assignment ranges. IPv6 direct accepts native global unicast only.
# Registry references and this conservative choice are documented in direct-dns.md.
_SPECIAL4 = tuple(ipaddress.ip_network(v) for v in (
    '0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8',
    '169.254.0.0/16', '172.16.0.0/12', '192.0.0.0/24', '192.0.2.0/24',
    '192.88.99.0/24', '192.168.0.0/16', '198.18.0.0/15',
    '198.51.100.0/24', '203.0.113.0/24', '224.0.0.0/4', '240.0.0.0/4'))
_SPECIAL6 = tuple(ipaddress.ip_network(v) for v in (
    '2001::/23', '2001:db8::/32', '2002::/16', '3fff::/20'))


def public_network(value):
    """Check the *whole* network, not just its first and last address."""
    if not isinstance(value, str) or '%' in value:
        raise ValueError('Numeric public CIDR required')
    network = ipaddress.ip_network(value, strict=True)
    if network.version == 4:
        valid = not any(network.overlaps(v) for v in _SPECIAL4)
    else:
        valid = network.subnet_of(ipaddress.ip_network('2000::/3')) and not any(
            network.overlaps(v) for v in _SPECIAL6)
    if not valid:
        raise ValueError('Special-purpose addresses are excluded from direct routing')
    return str(network)


def domain(value, *, suffix=False, service=False):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError('DNS hostname required')
    # A single terminal root dot is allowed; repeated dots are not.
    value = value[:-1] if value.endswith('.') else value
    try:
        value = value.encode('idna').decode('ascii').lower()
    except UnicodeError:
        raise ValueError('Invalid DNS hostname') from None
    pattern = r'[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?' if service else r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    if len(value) > 253 or not all(re.fullmatch(pattern, v) for v in value.split('.')):
        raise ValueError('Invalid DNS hostname')
    try:
        ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        raise ValueError('DNS IP literals are excluded')
    if suffix and '.' not in value and value != 'yandex':
        raise ValueError('Only .yandex is allowed as a top-level suffix')
    return value


class DirectProfile(Model):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False, frozen=True)
    id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,70}$')
    domains: tuple[str, ...] = Field(default=(), max_length=3000)
    networks: tuple[str, ...] = Field(default=(), max_length=3000)
    seedIps: tuple[str, ...] = Field(default=(), max_length=10000)
    maxTtlSeconds: int = Field(default=300, ge=1, le=600, strict=True)

    @field_validator('domains')
    @classmethod
    def valid_domains(cls, values):
        canonical = tuple(domain(v, suffix=True) for v in values)
        if len(set(canonical)) != len(canonical):
            raise ValueError('Duplicate domain suffix')
        return canonical

    @field_validator('networks')
    @classmethod
    def valid_networks(cls, values):
        canonical = tuple(public_network(v) for v in values)
        if len(set(canonical)) != len(canonical):
            raise ValueError('Duplicate direct CIDR')
        return canonical

    @field_validator('seedIps')
    @classmethod
    def valid_ips(cls, values):
        result = []
        for value in values:
            if not isinstance(value, str) or '/' in value or '%' in value:
                raise ValueError('Numeric public seed address required')
            address = ipaddress.ip_address(value)
            public_network(str(address) + ('/32' if address.version == 4 else '/128'))
            result.append(str(address))
        if len(set(result)) != len(result):
            raise ValueError('Duplicate direct seed IP')
        return tuple(result)

    def matches(self, name):
        try:
            name = domain(name, service=True)
        except ValueError:
            return False
        return any(name == suffix or name.endswith('.' + suffix) for suffix in self.domains)


