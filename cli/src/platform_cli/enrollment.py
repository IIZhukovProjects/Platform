"""Explicit operator-supplied initial SSH public key; contains no private material."""
import os
import stat
import json
from .client import ClientError


def preparation_input(path):
    descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(descriptor,'rb') as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size>16384:
            raise ClientError('Expected a bounded initial-enrollment settings file')
        raw=stream.read(16385)
    try:body=json.loads(raw)
    except (ValueError,UnicodeError):raise ClientError('Expected initial-enrollment settings JSON') from None
    if (not isinstance(body,dict) or set(body)!={'expectedGeneration','settings'}
            or type(body['expectedGeneration']) is not int or body['expectedGeneration']<0
            or not isinstance(body['settings'],dict)
            or set(body['settings'])-{'packages','ingress','terminalEnabled'}):
        raise ClientError('Expected generation and initial package/ingress settings only')
    return body


def initial_key(client, args):
    descriptor = os.open(args.public_key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            raise ClientError("Expected a bounded OpenSSH public key file")
        data = stream.read(16385)
    try:
        lines = data.decode("ascii").strip().splitlines()
        if len(lines) != 1:
            raise ValueError()
        parts = lines[0].split(maxsplit=2)
        if len(parts) < 2 or parts[0] not in ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521"):
            raise ValueError()
    except ValueError:
        raise ClientError("Expected one OpenSSH public key; verify its fingerprint through the provider console") from None
    from urllib.parse import quote
    return client.request("POST", "/vps/" + quote(args.vps, safe="") + "/enrollment/host-key",
        {"sshHost": args.host, "sshPort": args.port, "keyType": parts[0], "keyData": parts[1],
         "fingerprint": args.fingerprint}, headers={"If-Match": '"' + str(args.revision) + '"'})
