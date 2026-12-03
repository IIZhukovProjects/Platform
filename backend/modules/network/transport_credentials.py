"""Platform-only data-transport credentials: no workload binding or raw key API.

This prepares same-link endpoint envelopes. Root service delivery/acknowledgement
is a separate integration step; credential preparation never claims readiness.
"""
from platform_backend.infrastructure.database import authority_is_read,authority_advisory_lock
import hashlib
import json
import secrets as random
import time
from dataclasses import dataclass, field
from contextlib import nullcontext

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import BigInteger, Column, Integer, String, Table, Text, UniqueConstraint, insert, select

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.secrets.repository import SecretRecords
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.control_routes import transaction
from platform_backend.modules.vps.state_repository import agents, audit_events
from .egress_contracts import InternetConfiguration
from .egress_repository import Records
from .egress_topology import compile_topology

SYSTEM = Principal('service:internet-transport-credentials', True)
_PAIR_CONTEXT = object()
host_credentials = Table('internet_transport_host_credentials', metadata,
    Column('node_id', String, primary_key=True), Column('generation', Integer, primary_key=True),
    Column('context', Text, nullable=False), Column('secret_id', String, nullable=False),
    Column('secret_version', Integer, nullable=False), Column('public_key', Text, nullable=False))
link_credentials = Table('internet_transport_link_credentials', metadata,
    Column('link_id', String, primary_key=True), Column('incarnation', Integer, primary_key=True),
    Column('generation', Integer, primary_key=True), Column('context', Text, nullable=False),
    Column('carrier_id', String, nullable=False), Column('carrier_version', Integer, nullable=False),
    Column('client_id', String, nullable=False), Column('client_version', Integer, nullable=False),
    Column('client_public_key', Text, nullable=False))

deliveries = Table('internet_transport_credentials_deliveries', metadata,
    Column('id', String, primary_key=True), Column('link_id', String, nullable=False),
    Column('generation', Integer, nullable=False), Column('sequence', BigInteger, nullable=False),
    Column('intent', Text, nullable=False), Column('idempotency', String, unique=True, nullable=False),
    Column('request_hash', String, nullable=False),
    UniqueConstraint('link_id', 'generation', 'sequence'))


@dataclass(frozen=True)
class RootTransportEnvelope:
    payload: dict = field(repr=False)

    def public(self):
        return json.loads(canonical({key: value for key, value in self.payload.items()
                if key not in ('carrierKey', 'clientPrivateKey', 'hostPrivateKey')}))


def public_key(private):
    key = serialization.load_ssh_private_key(private.encode(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError('Expected transport Ed25519 private key')
    return key.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                        serialization.PublicFormat.OpenSSH).decode()


def keypair():
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                serialization.NoEncryption()).decode()
    return private, public_key(private)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


class TransportCredentials:
    def __init__(self, store, secrets, *, clock=time.time):
        self.store, self.secrets, self.clock = store, secrets, clock

    @staticmethod
    def require(actor):
        actor.require('network.internet.manage')
        actor.require('vps.agent.manage')
        actor.require('vps.prepare')

    def current(self, connection, link_id, incarnation):
        if type(incarnation) is not int or incarnation < 1:
            raise DomainError('invalid_input', 'Exact data transport incarnation required')
        revision, raw = Records(connection).config()
        if not raw:
            raise DomainError('conflict', 'Internet assignments are not configured')
        config = InternetConfiguration.model_validate(raw)
        hosts = {row['id']: dict(row) for row in connection.execute(select(repository.hosts)).mappings()}
        labels = {key: json.loads(host['public']).get('labels', {}) for key, host in hosts.items()}
        try:
            compiled = compile_topology(config.topology, labels)
        except ValueError:
            raise DomainError('conflict', 'Data transport assignments require reconciliation') from None
        allocation = next((item for item in Records(connection).allocations() if item['id'] == link_id), None)
        if (not allocation or not allocation['active'] or allocation['incarnation'] != incarnation
                or (allocation['gatewayVpsId'], allocation['exitVpsId']) not in
                    {(item.source_vps_id, item.exit_vps_id) for item in compiled.links}):
            raise DomainError('conflict', 'Data transport allocation was withdrawn or superseded')
        # Stable host IDs need NO KEY UPDATE for private operations: metadata
        # changes stay frozen while native observation FK checks may proceed.
        # Full UPDATE locks invert host/agent order with those receipt inserts.
        nodes = sorted((allocation['gatewayVpsId'], allocation['exitVpsId']))
        locked = {row['id']: dict(row) for row in connection.execute(select(repository.hosts).where(
            repository.hosts.c.id.in_(nodes)).order_by(repository.hosts.c.id).with_for_update(read=authority_is_read(connection), key_share=not authority_is_read(connection))).mappings()}
        hosts.update(locked)
        labels = {key: json.loads(host['public']).get('labels', {}) for key, host in hosts.items()}
        try:
            compile_topology(config.topology, labels)
        except ValueError:
            raise DomainError('conflict', 'Data transport assignments changed during preparation') from None
        states = {row['host_id']: row for row in connection.execute(select(agents).where(
            agents.c.host_id.in_(nodes)).order_by(agents.c.host_id).with_for_update(read=authority_is_read(connection))).mappings()}
        context = {}
        for node in nodes:
            host = hosts.get(node)
            state = states.get(node)
            if (not host or host['status'] != 'ready' or not state or state['status'] != 'ready'
                    or state['desired_status'] == 'revoked' or not state['remote_identity']
                    or state['observed_version'] != state['desired_version']):
                raise DomainError('conflict', 'Data transport requires a confirmed current native agent')
            public = json.loads(host['public'])
            from platform_backend.modules.vps.control_delivery import numeric
            address = numeric(host)
            pin = public.get('hostKeyFingerprint')
            if not pin:
                raise DomainError('conflict', 'Data transport requires independently confirmed host identities')
            context[node] = {'address': address, 'sshPin': pin, 'nativeIdentity': state['remote_identity']}
        return revision, config, allocation, context

    def audit(self, connection, actor, allocation, action, details=None):
        connection.execute(insert(audit_events).values(id=repository.identifier('audit'),
            host_id=allocation['exitVpsId'], action=action, actor=actor.user_id,
            operation_id=None, created_at=self.clock(), details=canonical(
                {'linkId': allocation['id'], 'incarnation': allocation['incarnation'], **(details or {})})))

    def key(self, connection, reference, version, *, read=False):
        if connection.dialect.name=="postgresql":
            # Secret mutations use the same lock; a final ACK cannot cross key revocation.
            authority_advisory_lock(connection,721411)
        secret = SecretRecords(connection).one(reference)
        if secret.status != 'active' or secret.bindings or secret.currentVersion != version:
            raise DomainError('conflict', 'Data transport credential is archived, rebound or superseded')
        if read:
            return self.secrets.reveal(SYSTEM, reference, version, connection=connection)['value']

    def create(self, connection, name, value):
        return self.secrets.create(SYSTEM, name,
            'Platform-only data transport credential; never bind to application workloads', [], value,
            connection=connection)

    def prepared(self, connection, config, allocation, context):
        link = connection.execute(select(link_credentials).where(
            link_credentials.c.link_id == allocation['id'],
            link_credentials.c.incarnation == allocation['incarnation'],
            link_credentials.c.generation == config.ownerGeneration)).mappings().first()
        host = connection.execute(select(host_credentials).where(
            host_credentials.c.node_id == allocation['exitVpsId'],
            host_credentials.c.generation == config.ownerGeneration)).mappings().first()
        if (not link or not host or link['context'] != canonical(context)
                or host['context'] != canonical(context[allocation['exitVpsId']])):
            raise DomainError('conflict', 'Prepare credentials for the current data transport identities')
        for reference, version in ((link['carrier_id'], link['carrier_version']),
                (link['client_id'], link['client_version']), (host['secret_id'], host['secret_version'])):
            self.key(connection, reference, version)
        return link, host

    def prepare(self, actor, link_id, expected_incarnation, *, connection=None):
        self.require(actor)
        with (nullcontext(connection) if connection is not None else transaction(self.store)) as connection:
            revision, config, allocation, context = self.current(connection, link_id, expected_incarnation)
            host = connection.execute(select(host_credentials).where(
                host_credentials.c.node_id == allocation['exitVpsId'],
                host_credentials.c.generation == config.ownerGeneration)).mappings().first()
            if host and host['context'] != canonical(context[allocation['exitVpsId']]):
                raise DomainError('conflict', 'Foreign host identity changed; explicit owner migration is required')
            existing = connection.execute(select(link_credentials).where(
                link_credentials.c.link_id == link_id, link_credentials.c.incarnation == expected_incarnation,
                link_credentials.c.generation == config.ownerGeneration)).mappings().first()
            if existing:
                link, host = self.prepared(connection, config, allocation, context)
            else:
                if not host:
                    private, public = keypair()
                    secret = self.create(connection, 'VPN data SSH host '+allocation['exitVpsId'], private)
                    host = dict(node_id=allocation['exitVpsId'], generation=config.ownerGeneration,
                        context=canonical(context[allocation['exitVpsId']]), secret_id=secret.id,
                        secret_version=secret.currentVersion, public_key=public)
                    connection.execute(insert(host_credentials).values(**host))
                else:
                    self.key(connection, host['secret_id'], host['secret_version'])
                private, public = keypair()
                client = self.create(connection, 'VPN data SSH client '+link_id, private)
                carrier = self.create(connection, 'VPN data ICMP '+link_id, random.token_hex(32))
                link = dict(link_id=link_id, incarnation=expected_incarnation, generation=config.ownerGeneration,
                    context=canonical(context), carrier_id=carrier.id, carrier_version=carrier.currentVersion,
                    client_id=client.id, client_version=client.currentVersion, client_public_key=public)
                connection.execute(insert(link_credentials).values(**link))
                self.audit(connection, actor, allocation, 'internet.transport.credentials.prepared',
                           {'generation': config.ownerGeneration, 'revision': revision})
            return {'linkId': link_id, 'incarnation': expected_incarnation, 'generation': config.ownerGeneration,
                'revision': revision, 'clientPublicKey': link['client_public_key'],
                'hostPublicKey': host['public_key'], 'status': 'prepared'}

    def issue(self, actor, link_id, expected_incarnation, *, expected_sequence, idempotency_key, ttl_seconds=3600, connection=None):
        """Freeze one paired intent before any native task or SSH export exists."""
        self.require(actor)
        if (type(expected_sequence) is not int or not 0 <= expected_sequence < 2**32-1
                or type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 86400
                or not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128):
            raise DomainError('invalid_input', 'Bounded data transport sequence, idempotency and lifetime required')
        idem = hashlib.sha256(canonical([actor.user_id, link_id, idempotency_key]).encode()).hexdigest()
        request_hash = hashlib.sha256(canonical([expected_incarnation, expected_sequence, ttl_seconds]).encode()).hexdigest()
        with (nullcontext(connection) if connection is not None else transaction(self.store)) as connection:
            revision, config, allocation, context = self.current(connection, link_id, expected_incarnation)
            self.prepared(connection, config, allocation, context)
            previous = connection.execute(select(deliveries).where(deliveries.c.idempotency == idem)).mappings().first()
            if previous:
                if previous['request_hash'] != request_hash:
                    raise DomainError('conflict', 'Data transport idempotency key belongs to another intent')
                return self.delivery_public(previous)
            old = connection.execute(select(deliveries).where(deliveries.c.link_id == link_id,
                deliveries.c.generation == config.ownerGeneration).order_by(deliveries.c.sequence.desc()).limit(1)).mappings().first()
            if (old['sequence'] if old else 0) != expected_sequence:
                raise DomainError('revision_mismatch', 'Data transport delivery sequence changed')
            if old and json.loads(old['intent']).get('operation') == 'withdraw' and expected_incarnation <= json.loads(old['intent'])['incarnation']:
                raise DomainError('conflict','Reactivation requires a new transport incarnation or owner generation')
            now = int(self.clock())
            intent = {'linkId': link_id, 'incarnation': expected_incarnation, 'generation': config.ownerGeneration,
                'revision': revision, 'sequence': expected_sequence+1, 'issuedAt': now, 'expiresAt': now+ttl_seconds,
                'gatewayVpsId': allocation['gatewayVpsId'], 'exitVpsId': allocation['exitVpsId'], 'context': context,
                'operation':'configure','allocation':allocation}
            row = dict(id=repository.identifier('tdel'), link_id=link_id, generation=config.ownerGeneration,
                sequence=expected_sequence+1, intent=canonical(intent), idempotency=idem, request_hash=request_hash)
            connection.execute(insert(deliveries).values(**row))
            self.audit(connection, actor, allocation, 'internet.transport.credentials.issued',
                {'deliveryId': row['id'], 'sequence': intent['sequence'], 'expiresAt': intent['expiresAt']})
            return self.delivery_public(row)

    @staticmethod
    def delivery_public(row):
        intent = json.loads(row['intent'])
        return {key: value for key, value in intent.items() if key != 'context'} | {
            'deliveryId': row['id'], 'status': 'prepared'}

    def checked_delivery(self, connection, delivery_id, *, node_id=_PAIR_CONTEXT):
        """One current pair check; callers retain the same authority transaction."""
        row = connection.execute(select(deliveries).where(deliveries.c.id == delivery_id)).mappings().first()
        if not row:
            raise DomainError('not_found', 'Data transport delivery not found')
        intent = json.loads(row['intent'])
        if intent.get('operation','configure') != 'configure':
            raise DomainError('conflict','Data transport delivery is withdrawn')
        revision, config, allocation, context = self.current(connection, intent['linkId'], intent['incarnation'])
        if (config.ownerGeneration != intent['generation'] or revision != intent['revision']
                or context != intent['context'] or not intent['issuedAt'] <= self.clock()+1
                or not self.clock() < intent['expiresAt']):
            raise DomainError('conflict', 'Data transport delivery is expired or superseded')
        latest = connection.scalar(select(deliveries.c.sequence).where(deliveries.c.link_id == allocation['id'],
            deliveries.c.generation == config.ownerGeneration).order_by(deliveries.c.sequence.desc()).limit(1))
        if latest != row['sequence']:
            raise DomainError('conflict', 'Data transport delivery has a newer sequence')
        if node_id is not _PAIR_CONTEXT and node_id not in (allocation['gatewayVpsId'], allocation['exitVpsId']):
            raise DomainError('forbidden', 'Node does not own this data transport endpoint')
        link, host = self.prepared(connection, config, allocation, context)
        return intent, revision, config, allocation, context, link, host

    def checked_context(self, actor, delivery_id, link_id, incarnation, *, connection):
        """Return public peer identities after one complete live pair validation."""
        self.require(actor)
        if type(incarnation) is not int or incarnation < 1:
            raise DomainError('invalid_input', 'Exact data transport incarnation required')
        _, _, _, allocation, context, _, _ = self.checked_delivery(connection, delivery_id)
        if allocation['id'] != link_id or allocation['incarnation'] != incarnation:
            raise DomainError('conflict', 'Data transport context belongs to another allocation')
        return context

    def for_node(self, actor, delivery_id, node_id, *, connection=None, read_keys=True):
        """Revalidate and reveal only this immutable endpoint's required secrets."""
        self.require(actor)
        with (nullcontext(connection) if connection is not None else transaction(self.store)) as connection:
            intent, revision, config, allocation, context, link, host = self.checked_delivery(
                connection, delivery_id, node_id=node_id)
            if read_keys is False:
                return RootTransportEnvelope({'nodeId':node_id,'generation':config.ownerGeneration,'revision':revision,
                    'sequence':intent['sequence'],'issuedAt':intent['issuedAt'],'expiresAt':intent['expiresAt'],
                    'allocation':allocation})
            client_side = node_id == allocation['gatewayVpsId']
            carrier = self.key(connection, link['carrier_id'], link['carrier_version'], read=True)
            client = self.key(connection, link['client_id'], link['client_version'], read=True) if client_side else None
            server = self.key(connection, host['secret_id'], host['secret_version'], read=True) if not client_side else None
            import re
            try:
                if not isinstance(carrier, str) or not re.fullmatch('[a-f0-9]{64}', carrier):
                    raise ValueError()
                if client_side and public_key(client) != link['client_public_key']:
                    raise ValueError()
                if not client_side and public_key(server) != host['public_key']:
                    raise ValueError()
            except (TypeError, ValueError):
                raise DomainError('conflict', 'Data transport credential does not match its public identity') from None
            envelope = RootTransportEnvelope({'nodeId': node_id, 'generation': config.ownerGeneration,
                'revision': revision, 'sequence': intent['sequence'], 'issuedAt': intent['issuedAt'], 'expiresAt': intent['expiresAt'],
                'allocation': allocation,
                'peerAddress': context[allocation['exitVpsId'] if client_side else allocation['gatewayVpsId']]['address'],
                'carrierKey': carrier, 'clientPrivateKey': client, 'clientPublicKey': link['client_public_key'],
                'hostPrivateKey': server, 'hostPublicKey': host['public_key']})
            self.audit(connection, actor, allocation, 'internet.transport.endpoint.prepared', {'nodeId': node_id,
                'deliveryId': delivery_id, 'sequence': intent['sequence'], 'generation': config.ownerGeneration,
                'revision': revision, 'expiresAt': intent['expiresAt']})
            return envelope

    def negative_context(self, connection, node):
        host = connection.execute(select(repository.hosts).where(repository.hosts.c.id==node).with_for_update(read=authority_is_read(connection), key_share=not authority_is_read(connection))).mappings().first()
        state = connection.execute(select(agents).where(agents.c.host_id==node).with_for_update(read=authority_is_read(connection))).mappings().first()
        if not host or not state or not state['remote_identity']:
            raise DomainError('conflict','Native identity is unavailable for transport withdrawal')
        from platform_backend.modules.vps.control_delivery import numeric
        pin = json.loads(host['public']).get('hostKeyFingerprint')
        if not pin:raise DomainError('conflict','Confirmed host identity required for withdrawal')
        return {'address':numeric(host),'sshPin':pin,'nativeIdentity':state['remote_identity']}

    def issue_withdrawal(self, actor, link_id, expected_incarnation, *, expected_sequence,
                         idempotency_key, connection=None):
        self.require(actor)
        if (type(expected_incarnation) is not int or expected_incarnation<1
                or type(expected_sequence) is not int or not 0<=expected_sequence<2**32-1
                or not isinstance(idempotency_key,str) or not 1<=len(idempotency_key)<=128):
            raise DomainError('invalid_input','Exact bounded withdrawal authority required')
        idem=hashlib.sha256(canonical([actor.user_id,link_id,'withdraw',idempotency_key]).encode()).hexdigest()
        request_hash=hashlib.sha256(canonical([expected_incarnation,expected_sequence]).encode()).hexdigest()
        with (nullcontext(connection) if connection is not None else transaction(self.store)) as connection:
            previous=connection.execute(select(deliveries).where(deliveries.c.idempotency==idem)).mappings().first()
            if previous:
                if previous['request_hash']!=request_hash:raise DomainError('conflict','Withdrawal idempotency key belongs to another intent')
                return self.delivery_public(previous)
            revision,raw=Records(connection).config()
            if not raw:raise DomainError('conflict','Internet configuration is unavailable')
            config=InternetConfiguration.model_validate(raw)
            allocation=next((a for a in Records(connection).allocations() if a['id']==link_id),None)
            if allocation is None or allocation['incarnation']!=expected_incarnation:
                raise DomainError('conflict','Exact recorded transport allocation required for withdrawal')
            old=connection.execute(select(deliveries).where(deliveries.c.link_id==link_id,
                deliveries.c.generation==config.ownerGeneration).order_by(deliveries.c.sequence.desc()).limit(1)).mappings().first()
            if (old['sequence'] if old else 0)!=expected_sequence:
                raise DomainError('revision_mismatch','Data transport delivery sequence changed')
            last=old or connection.execute(select(deliveries).where(deliveries.c.link_id==link_id).order_by(
                deliveries.c.generation.desc(),deliveries.c.sequence.desc()).limit(1)).mappings().first()
            before=json.loads(last['intent']) if last else None
            # Never reinterpret a later incarnation as the last actually dispatched TUN.
            snapshot=json.loads(canonical(before.get('allocation') or {**allocation,'incarnation':before['incarnation']})) if before else dict(allocation)
            snapshot['active']=True
            context=before['context'] if before else {node:self.negative_context(connection,node)
                for node in sorted((allocation['gatewayVpsId'],allocation['exitVpsId']))}
            now=int(self.clock())
            intent={'linkId':link_id,'incarnation':snapshot['incarnation'],'generation':config.ownerGeneration,
                'revision':revision,'sequence':expected_sequence+1,'issuedAt':now,'expiresAt':now+86400,
                'gatewayVpsId':allocation['gatewayVpsId'],'exitVpsId':allocation['exitVpsId'],
                'context':context,'operation':'withdraw','allocation':snapshot}
            row=dict(id=repository.identifier('tdel'),link_id=link_id,generation=config.ownerGeneration,
                sequence=expected_sequence+1,intent=canonical(intent),idempotency=idem,request_hash=request_hash)
            connection.execute(insert(deliveries).values(**row))
            self.audit(connection,actor,allocation,'internet.transport.withdrawal.issued',
                {'deliveryId':row['id'],'sequence':intent['sequence']})
            return self.delivery_public(row)

    def withdrawal_for_node(self, actor, delivery_id, node_id, *, connection=None):
        self.require(actor)
        with (nullcontext(connection) if connection is not None else transaction(self.store)) as connection:
            row=connection.execute(select(deliveries).where(deliveries.c.id==delivery_id)).mappings().first()
            if not row:raise DomainError('not_found','Transport withdrawal not found')
            intent=json.loads(row['intent']);_,raw=Records(connection).config()
            latest=connection.scalar(select(deliveries.c.sequence).where(deliveries.c.link_id==row['link_id'],
                deliveries.c.generation==row['generation']).order_by(deliveries.c.sequence.desc()).limit(1))
            if (intent.get('operation')!='withdraw' or not raw or InternetConfiguration.model_validate(raw).ownerGeneration!=intent['generation']
                    or latest!=intent['sequence'] or node_id not in (intent['gatewayVpsId'],intent['exitVpsId'])):
                raise DomainError('conflict','Transport withdrawal is superseded or has another owner')
            if self.negative_context(connection,node_id)!=intent['context'][node_id]:
                raise DomainError('conflict','Withdrawal target native identity changed; explicit migration required')
            return RootTransportEnvelope({'nodeId':node_id,**{key:intent[key] for key in
                ('generation','revision','sequence','issuedAt','expiresAt','allocation')}})
