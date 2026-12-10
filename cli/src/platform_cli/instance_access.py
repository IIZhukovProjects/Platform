"""Private operator profiles. Deployment never fetches credentials from a hub."""

import json
import paramiko
from contextlib import contextmanager, ExitStack
from pathlib import Path

from .client import ClientError, load, private_write
from .instance_ssh import open_host


class AccessProfile:
    def __init__(self, directory, name):
        self.path = Path(directory) / 'access' / (name + '.json')
        self.data = load(self.path) if self.path.exists() else {'version': 1, 'hosts': {}}
        if self.data.get('version') != 1 or not isinstance(self.data.get('hosts'), dict):
            raise ClientError('Unsupported local deployment profile')

    def save(self):
        private_write(self.path, json.dumps(self.data, indent=2) + '\n')

    def remember(self, address, credential, fingerprint):
        self.data['hosts'][address] = {**credential, 'fingerprint': fingerprint}

    def configuration(self):
        return dict(self.data.get('configuration', {}))

    def token(self):
        return self.data.get('controlToken') or self.configuration().get('PLATFORM_CONTROL_TOKEN')

    @contextmanager
    def connect(self, addresses, *, pins=None, credentials=None, confirm=None, jump=''):
        pins, credentials = pins or {}, credentials or {}
        order = list(dict.fromkeys([*([jump] if jump else []), *addresses]))
        with ExitStack() as stack:
            nodes = {}
            for address in order:
                credential = credentials.get(address) or self.data['hosts'].get(address)
                if not credential:
                    raise ClientError('Missing local SSH credentials for ' + address)
                expected = pins.get(address) or credential.get('fingerprint')
                password = credential.get('password')
                if credential.get('passwordFile'):
                    password = Path(credential['passwordFile']).expanduser().read_text().strip()
                try:
                    node = open_host(address, password, expected=expected, confirm=confirm,
                        identity_file=credential.get('identityFile'), port=credential.get('port', 22),
                        username=credential.get('username', 'root'),
                        bastion=nodes[jump].client if jump in nodes else None)
                except (paramiko.SSHException, OSError, ValueError) as error:
                    raise ClientError('SSH access failed for ' + address + ' (' + type(error).__name__ + ')') from None
                nodes[address] = node
                stack.callback(node.client.close)
                self.remember(address, credential, node.key)
            self.save()
            yield nodes


def credential_arguments(args, profile, addresses):
    """References stay local; no passwords in command arguments or public state."""
    result = {h: dict(v) for h, v in profile.data['hosts'].items()}
    for field, attr in [('passwordFile', 'password_file'), ('identityFile', 'identity_file')]:
        for item in getattr(args, attr, None) or []:
            address, separator, path = item.partition('=')
            if not separator or address not in addresses or not path:
                raise ClientError('Expected VPS=FILE for --' + attr.replace('_', '-'))
            p = Path(path).expanduser().resolve()
            if not p.is_file():
                raise ClientError('SSH credential file does not exist: ' + str(p))
            result[address] = {'username': 'root', 'port': 22, field: str(p),
                               **({'fingerprint': result[address]['fingerprint']} if address in result and result[address].get('fingerprint') else {})}
    return result
