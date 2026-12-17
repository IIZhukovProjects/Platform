"""Read authoritative DNS and preserve the original cache drain interval."""

import dns.flags
import dns.message
import dns.query
import dns.rdatatype
import dns.resolver

from platform_backend.common.errors import DomainError


def public_records(hostname, *, resolver=None, query=None, seen=()):
    if hostname in seen or len(seen) >= 8:
        raise DomainError("conflict", "DNS alias chain is cyclic or too long")
    resolver = resolver or dns.resolver.Resolver(configure=False)
    if not resolver.nameservers:
        resolver.nameservers = ["1.1.1.1", "8.8.8.8"]
    resolver.lifetime = 4
    query = query or dns.query.tcp
    try:
        zone = dns.resolver.zone_for_name(hostname, resolver=resolver)
        authorities = resolver.resolve(zone, "NS", search=False)
        responses = []
        for server in list(authorities)[:4]:
            for address in list(resolver.resolve(server.target, "A", search=False))[:2]:
                try:
                    response = query(
                        dns.message.make_query(hostname, "A"), str(address), timeout=3
                    )
                except (OSError, dns.exception.DNSException):
                    continue
                if response.flags & dns.flags.AA:
                    responses.append(response)
                    break
            if responses:
                break
        if not responses:
            raise DomainError("conflict", "Authoritative DNS is unavailable")
        response = responses[0]
        if response.rcode() != 0:
            raise DomainError(
                "conflict", "Public hostname is not available in authoritative DNS"
            )
        addresses, ttl = set(), 0
        for rrset in response.answer:
            ttl = max(ttl, rrset.ttl)
            if rrset.rdtype == dns.rdatatype.A:
                addresses.update(str(record) for record in rrset)
            elif rrset.rdtype == dns.rdatatype.CNAME:
                alias = public_records(
                    str(rrset[0].target).rstrip("."),
                    resolver=resolver,
                    query=query,
                    seen=(*seen, hostname),
                )
                addresses.update(alias["addresses"])
                ttl = max(ttl, alias["ttl"])
        if not addresses:
            raise DomainError(
                "conflict", "Public hostname has no authoritative IPv4 records"
            )
        # An IPv6 edge needs an explicit target binding; this provider moves IPv4.
        try:
            ipv6 = resolver.resolve(hostname, "AAAA", search=False)
        except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
            ipv6 = []
        if ipv6:
            raise DomainError(
                "conflict",
                "Remove or separately migrate IPv6 ingress records before moving this edge",
            )
        if ttl > 7 * 86400:
            raise DomainError("conflict", "Lower the public DNS TTL before migration")
        return {"addresses": sorted(addresses), "ttl": ttl}
    except (OSError, dns.exception.DNSException):
        raise DomainError(
            "conflict", "Cannot verify authoritative public DNS"
        ) from None
