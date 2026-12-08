"""Privileged control credentials are never application/runtime bindings.

Relations remain protected across credential retirement; the ordinary secret
catalog still owns storage, versioning and audit. No raw value is read here.
"""
from sqlalchemy import inspect,select,or_,Table,Column,String,insert
from platform_backend.infrastructure.database import metadata,authority_is_read,authority_advisory_lock

internal_credentials=Table('platform_internal_credentials',metadata,
    Column('secret_id',String,primary_key=True),Column('purpose',String,nullable=False))

REFERENCES={
    'platform_internal_credentials':('secret_id',),
    'vps_agent_control_deliveries':('secret_id',),
    'internet_transport_host_credentials':('secret_id',),
    'internet_transport_link_credentials':('carrier_id','client_id'),
}


def is_control_credential(connection,identity):
    schema=connection.get_execution_options().get('schema_translate_map',{}).get(None)
    inspector=inspect(connection)
    for name,columns in REFERENCES.items():
        table=metadata.tables.get(name)
        # Secret-only stores and old schemas do not have the control relations.
        if table is None or not inspector.has_table(name,schema=schema):continue
        if connection.execute(select(table.c[columns[0]]).where(or_(
                *(table.c[column]==identity for column in columns))).limit(1)).first():return True
    return False


PROXY_SIGNING='internet.proxy-signing'
RELAY_CA='internet.relay-ca'
RELAY_TLS='internet.relay-tls'


def purpose(connection,identity):
    from platform_backend.infrastructure.metadata_reads import metadata_read
    return metadata_read(connection, ('secret.purpose', identity), lambda:
        connection.scalar(select(internal_credentials.c.purpose).where(internal_credentials.c.secret_id==identity)))


def credential(connection,identity,version,expected_purpose,*,reserve=False):
    """No raw read; linearize immutable purpose and current metadata with writes."""
    from platform_backend.common.errors import DomainError
    from .repository import SecretRecords
    if reserve and authority_is_read(connection):raise ValueError('Cannot reserve credentials during read authorization')
    authority_advisory_lock(connection,721411)
    secret=SecretRecords(connection).one(identity)
    if type(version) is not int or secret.status!='active' or secret.bindings or secret.currentVersion!=version:
        raise DomainError('conflict','Internal credential is archived, rebound or superseded')
    existing=purpose(connection,identity)
    if existing is not None and existing!=expected_purpose:
        raise DomainError('conflict','Internal credential belongs to another purpose')
    if existing is None:
        if is_control_credential(connection,identity):
            raise DomainError('conflict','Internal credential belongs to another purpose')
        if reserve:connection.execute(insert(internal_credentials).values(secret_id=identity,purpose=expected_purpose))
        else:raise DomainError('conflict','Internal credential purpose is not reserved')
    return secret


def backfill_internet_signing(connection):
    """Protect previously assigned signing refs even if a legacy binding is invalid.

    No private material is read. Runtime metadata checks deny malformed/bound keys;
    their old references stay reserved after later configuration/key retirement.
    """
    import json
    table=metadata.tables['internet_configuration']
    for raw in connection.execute(select(table.c.payload)).scalars():
        for proxy in json.loads(raw).get('proxies',[]):
            identity=proxy.get('signingSecretRef')
            if identity and purpose(connection,identity) is None:
                connection.execute(insert(internal_credentials).values(secret_id=identity,purpose=PROXY_SIGNING))
