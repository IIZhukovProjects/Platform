"""VPS DNS label normalization, independent of the installer."""
import re


def host_dns_label(name):
    result = re.sub("[^a-z0-9-]", "-", name.lower()).strip("-")[:63]
    if not result:
        raise ValueError("Invalid host DNS name")
    return result
