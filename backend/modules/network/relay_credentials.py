"""Platform-only relay PKI. Public preparation is never a runtime readiness ACK."""
from platform_backend.infrastructure.database import authority_is_read,authority_advisory_lock
import ipaddress,json,re,time
from contextlib import nullcontext
from dataclasses import dataclass,field
from datetime import datetime,timedelta,timezone
from urllib.parse import urlsplit
from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID,ExtendedKeyUsageOID
from sqlalchemy import Table,Column,Integer,String,Text,Float,select,insert,update
from platform_backend.infrastructure.database import metadata
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.secrets.protected_credentials import credential,RELAY_CA,RELAY_TLS
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.state_repository import agents
from platform_backend.modules.vps.control_routes import transaction
from .egress_contracts import InternetConfiguration
from .egress_repository import Records
from .egress_topology import compile_topology

SYSTEM=Principal('service:internet-relay-credentials',True)
authorities=Table('internet_relay_authorities',metadata,
    Column('generation',Integer,primary_key=True),Column('secret_id',String,nullable=False),
    Column('secret_version',Integer,nullable=False),Column('certificate',Text,nullable=False),
    Column('fingerprint',String,nullable=False),Column('expires_at',Float,nullable=False))
certificates=Table('internet_relay_certificates',metadata,
    Column('node_id',String,primary_key=True),Column('generation',Integer,primary_key=True),
    Column('context',Text,nullable=False),Column('secret_id',String,nullable=False),
    Column('secret_version',Integer,nullable=False),Column('fingerprint',String,nullable=False),
    Column('expires_at',Float,nullable=False))


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'))
def pem(key):return key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()).decode()
def cert_pem(cert):return cert.public_bytes(serialization.Encoding.PEM).decode()
def fingerprint(cert):return cert.fingerprint(hashes.SHA256()).hex()
def name(label):return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,label)])
def public_key(key):return key.public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
def deadline(cert):
    value=cert.not_valid_after_utc if hasattr(cert,'not_valid_after_utc') else cert.not_valid_after.replace(tzinfo=timezone.utc)
    return value.timestamp()


@dataclass(frozen=True)
class RelayTLSMaterial:
    payload:dict=field(repr=False)


class RelayTLSCredentials:
    def __init__(self,store,secrets,*,clock=time.time):self.store,self.secrets,self.clock=store,secrets,clock

    @staticmethod
    def require(actor):
        actor.require('network.internet.manage');actor.require('vps.agent.manage');actor.require('vps.prepare')

    def current(self,connection,node,revision,generation):
        if connection.dialect.name=='postgresql':authority_advisory_lock(connection,721430)
        current,raw=Records(connection).config()
        if type(revision) is not int or type(generation) is not int or current!=revision or not raw or raw['ownerGeneration']!=generation:
            raise DomainError('conflict','Exact current relay configuration required')
        config=InternetConfiguration.model_validate(raw)
        hosts={row['id']:dict(row) for row in connection.execute(select(repository.hosts)).mappings()}
        host=connection.execute(select(repository.hosts).where(repository.hosts.c.id==node).with_for_update(read=authority_is_read(connection), key_share=not authority_is_read(connection))).mappings().first()
        state=connection.execute(select(agents).where(agents.c.host_id==node).with_for_update(read=authority_is_read(connection))).mappings().first()
        if (not host or host['status']!='ready' or not state or state['status']!='ready' or state['desired_status']=='revoked'
                or not state['remote_identity'] or state['observed_version']!=state['desired_version']):
            raise DomainError('conflict','Relay TLS requires a confirmed current native agent')
        hosts[node]=host
        labels={key:json.loads(value['public']).get('labels',{}) for key,value in hosts.items()}
        try:compile_topology(config.topology,labels)
        except ValueError:raise DomainError('conflict','Relay assignments require reconciliation') from None
        proxy=next((p for p in config.proxies if p.vpsId==node),None)
        if proxy is None:raise DomainError('conflict','Node is not an assigned HTTP proxy')
        from platform_backend.modules.vps.control_delivery import numeric
        public=json.loads(host['public']);pin=public.get('hostKeyFingerprint')
        if not pin:raise DomainError('conflict','Relay TLS requires an independently confirmed host identity')
        parsed=urlsplit(proxy.url)
        if (parsed.port or 443)!=8443:raise DomainError('conflict','Managed relay requires the assigned fixed port8443')
        hostname=parsed.hostname
        try:hostname=str(ipaddress.ip_address(hostname))
        except ValueError:
            try:hostname=hostname.encode('idna').decode('ascii').lower()
            except UnicodeError:raise DomainError('conflict','Relay endpoint requires a valid TLS host name') from None
            if (len(hostname)>253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',label) for label in hostname.split('.'))):
                raise DomainError('conflict','Relay endpoint requires a valid TLS host name')
        return {'nodeId':node,'generation':generation,'endpoint':proxy.url,'serverName':hostname,
            'address':numeric(host),'sshPin':pin,'nativeIdentity':state['remote_identity']}

    def create(self,connection,label,purpose,value):
        secret=self.secrets.create(SYSTEM,label,'Platform-only relay TLS material; never bind to applications',[],canonical(value),connection=connection)
        credential(connection,secret.id,secret.currentVersion,purpose,reserve=True)
        return secret

    def read(self,connection,row,purpose):
        credential(connection,row['secret_id'],row['secret_version'],purpose)
        try:return json.loads(self.secrets.reveal(SYSTEM,row['secret_id'],row['secret_version'],connection=connection)['value'])
        except (ValueError,TypeError):raise DomainError('conflict','Invalid internal relay TLS material') from None

    def authority(self,connection,generation,*,create=False):
        row=connection.execute(select(authorities).where(authorities.c.generation==generation)).mappings().first()
        if row is None and create:
            key=ec.generate_private_key(ec.SECP256R1());now=datetime.fromtimestamp(self.clock(),timezone.utc)
            subject=name('Platform internet relay generation '+str(generation))
            cert=(x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5)).not_valid_after(now+timedelta(days=397))
                .add_extension(x509.BasicConstraints(ca=True,path_length=0),critical=True)
                .add_extension(x509.KeyUsage(False,False,False,False,False,True,True,False,False),critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),critical=False).sign(key,hashes.SHA256()))
            secret=self.create(connection,'VPN relay CA generation '+str(generation),RELAY_CA,{'certificate':cert_pem(cert),'privateKey':pem(key)})
            row=dict(generation=generation,secret_id=secret.id,secret_version=secret.currentVersion,
                certificate=cert_pem(cert),fingerprint=fingerprint(cert),expires_at=deadline(cert))
            connection.execute(insert(authorities).values(**row))
        if row is None:raise DomainError('conflict','Prepare relay TLS for this generation first')
        credential(connection,row['secret_id'],row['secret_version'],RELAY_CA)
        try:
            cert=x509.load_pem_x509_certificate(row['certificate'].encode())
            cert.public_key().verify(cert.signature,cert.tbs_certificate_bytes,ec.ECDSA(cert.signature_hash_algorithm))
            if (fingerprint(cert)!=row['fingerprint'] or deadline(cert)!=row['expires_at'] or cert.issuer!=cert.subject
                    or not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca):raise ValueError
        except Exception:raise DomainError('conflict','Invalid public relay CA identity') from None
        if row['expires_at']<=self.clock()+3600:raise DomainError('conflict','Relay CA requires an explicit generation rotation')
        return row

    def certificate(self,connection,context,*,read=False):
        row=connection.execute(select(certificates).where(certificates.c.node_id==context['nodeId'],
            certificates.c.generation==context['generation'])).mappings().first()
        ca=self.authority(connection,context['generation'])
        if not row or row['context']!=canonical(context) or row['expires_at']<=self.clock()+60:
            raise DomainError('conflict','Prepare TLS for the current proxy endpoint and native identity')
        credential(connection,row['secret_id'],row['secret_version'],RELAY_TLS)
        if not read:return row,ca
        bundle=self.read(connection,row,RELAY_TLS)
        try:
            cert=x509.load_pem_x509_certificate(bundle['certificate'].encode());key=serialization.load_pem_private_key(bundle['privateKey'].encode(),None)
            issuer=x509.load_pem_x509_certificate(ca['certificate'].encode())
            issuer.public_key().verify(cert.signature,cert.tbs_certificate_bytes,ec.ECDSA(cert.signature_hash_algorithm))
            san=cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            try:target=x509.IPAddress(ipaddress.ip_address(context['serverName']))
            except ValueError:target=x509.DNSName(context['serverName'])
            if (bundle['serverName']!=context['serverName'] or bundle['caCertificate']!=ca['certificate']
                    or fingerprint(cert)!=row['fingerprint'] or deadline(cert)!=row['expires_at']
                    or public_key(key.public_key())!=public_key(cert.public_key()) or target not in san
                    or cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
                    or ExtendedKeyUsageOID.SERVER_AUTH not in cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value):
                raise ValueError
        except Exception:raise DomainError('conflict','Relay TLS material differs from its reserved public identity') from None
        return row,ca,RelayTLSMaterial(bundle)

    def public(self,row,ca,context):
        return {'nodeId':context['nodeId'],'generation':context['generation'],'endpoint':context['endpoint'],
            'serverName':context['serverName'],'certificateFingerprint':row['fingerprint'],'expiresAt':row['expires_at'],
            'caCertificate':ca['certificate'],'caFingerprint':ca['fingerprint'],
            'credentialRef':row['secret_id'],'credentialVersion':row['secret_version']}

    def prepare(self,actor,node,revision,generation,*,connection=None):
        self.require(actor)
        with (nullcontext(connection) if connection is not None else transaction(self.store)) as connection:
            context=self.current(connection,node,revision,generation);ca=self.authority(connection,generation,create=True)
            old=connection.execute(select(certificates).where(certificates.c.node_id==node,certificates.c.generation==generation)).mappings().first()
            if old and old['context']==canonical(context) and old['expires_at']>self.clock()+86400:
                row,ca=self.certificate(connection,context)
                return self.public(row,ca,context)
            # Existing archived/replaced material requires explicit repair, not silent resurrection.
            if old:credential(connection,old['secret_id'],old['secret_version'],RELAY_TLS)
            bundle=self.read(connection,ca,RELAY_CA)
            try:
                issuer=x509.load_pem_x509_certificate(bundle['certificate'].encode())
                key=serialization.load_pem_private_key(bundle['privateKey'].encode(),None)
                if bundle['certificate']!=ca['certificate'] or fingerprint(issuer)!=ca['fingerprint'] or public_key(key.public_key())!=public_key(issuer.public_key()):raise ValueError
            except Exception:raise DomainError('conflict','Relay CA material differs from its reserved public identity') from None
            leaf=ec.generate_private_key(ec.SECP256R1());now=datetime.fromtimestamp(self.clock(),timezone.utc)
            try:san=x509.IPAddress(ipaddress.ip_address(context['serverName']))
            except ValueError:san=x509.DNSName(context['serverName'])
            until=min(now+timedelta(days=7),datetime.fromtimestamp(ca['expires_at'],timezone.utc))
            cert=(x509.CertificateBuilder().subject_name(name('Platform VPN proxy')).issuer_name(issuer.subject).public_key(leaf.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5)).not_valid_after(until)
                .add_extension(x509.BasicConstraints(ca=False,path_length=None),critical=True)
                .add_extension(x509.SubjectAlternativeName([san]),critical=False)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),critical=False)
                .add_extension(x509.KeyUsage(True,False,False,False,False,False,False,False,False),critical=True)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()),critical=False).sign(key,hashes.SHA256()))
            secret=self.create(connection,'VPN relay '+node+' TLS',RELAY_TLS,dict(serverName=context['serverName'],
                certificate=cert_pem(cert),privateKey=pem(leaf),caCertificate=ca['certificate']))
            row=dict(node_id=node,generation=generation,context=canonical(context),secret_id=secret.id,
                secret_version=secret.currentVersion,fingerprint=fingerprint(cert),expires_at=deadline(cert))
            if old:connection.execute(update(certificates).where(certificates.c.node_id==node,certificates.c.generation==generation).values(**row))
            else:connection.execute(insert(certificates).values(**row))
            return self.public(row,ca,context)

    def for_node(self,connection,node,revision,generation,reference,version,*,read=False):
        context=self.current(connection,node,revision,generation)
        row,ca=self.certificate(connection,context)
        if type(version) is not int or (reference,version)!=(row['secret_id'],row['secret_version']):raise DomainError('conflict','Relay TLS delivery was superseded')
        return self.certificate(connection,context,read=True)[2] if read else self.public(row,ca,context)
