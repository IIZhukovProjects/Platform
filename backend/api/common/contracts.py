"""Canonical domain model registry for HTTP fixture serialization."""
from platform_backend.modules.projects.models import Project, Application, Environment, Service
from platform_backend.modules.delivery.models import Instance, Repository, SourceSnapshot, Build, Artifact, Release, ConfigurationVersion, DeploymentPlan, Deployment
from platform_backend.modules.vps.models import Vps, TerminalSession
from platform_backend.modules.system.models import Operation, Overview, Integration
from platform_backend.modules.data.models import DataConnection, DataResource, S3ResourceExample, ResourceBinding, AccessGrant, DatabaseSchema, DatabaseTable, QueryResult, S3Entry, Transfer, Backup
from platform_backend.modules.secrets.models import Secret, SecretBinding, CredentialMetadata
from platform_backend.modules.identity.models import User, Membership, Role, Session, Passkey
from platform_backend.modules.observability.models import Alert, Notification, MetricSeries, LogEntry, AuditEvent

ENTITY_MODELS = {'Project': Project, 'Application': Application, 'Environment': Environment, 'Service': Service, 'Instance': Instance, 'Vps': Vps, 'TerminalSession': TerminalSession, 'Repository': Repository, 'SourceSnapshot': SourceSnapshot, 'Build': Build, 'Artifact': Artifact, 'Release': Release, 'ConfigurationVersion': ConfigurationVersion, 'DeploymentPlan': DeploymentPlan, 'Deployment': Deployment, 'Operation': Operation, 'DataConnection': DataConnection, 'DataResource': DataResource, 'S3ResourceExample': S3ResourceExample, 'ResourceBinding': ResourceBinding, 'AccessGrant': AccessGrant, 'DatabaseSchema': DatabaseSchema, 'DatabaseTable': DatabaseTable, 'QueryResult': QueryResult, 'S3Entry': S3Entry, 'Transfer': Transfer, 'Backup': Backup, 'Secret': Secret, 'SecretBinding': SecretBinding, 'CredentialMetadata': CredentialMetadata, 'User': User, 'Membership': Membership, 'Role': Role, 'Session': Session, 'Passkey': Passkey, 'Alert': Alert, 'Notification': Notification, 'MetricSeries': MetricSeries, 'LogEntry': LogEntry, 'AuditEvent': AuditEvent, 'Overview': Overview, 'Integration': Integration}
