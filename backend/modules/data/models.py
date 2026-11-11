"""data domain models; no HTTP or mock dependencies."""
from __future__ import annotations
from typing import Literal
from pydantic import AwareDatetime, JsonValue, model_validator
from platform_backend.common.models import Count, Error, Id, Model


class BackupLastVerification(Model):
    status: str
    verifiedAt: AwareDatetime
    restoreOperationId: Id

class MultipartPart(Model):
    partNumber: int
    url: str | None
    expiresAt: AwareDatetime

class DataConnectionConfig(Model):
    host: str
    port: Count
    version: str
    tlsMode: str
    credentialRef: str

class DataResourceSize(Model):
    bytes: Count
    kind: str
    measuredAt: AwareDatetime
    source: str

class DataResourceDetails(Model):
    encoding: str
    collation: str
    schemaCount: Count
    tableCount: Count
    activeConnections: Count
    connectionLimit: Count
    ownerRoleId: Id

class DataResourceBackupPolicy(Model):
    enabled: bool
    schedule: str | None
    timezone: str
    retentionDays: Count | None
    lastSuccessfulBackupId: Id | None
    lastRestoreTestAt: AwareDatetime | None

class DataResourceObservation(Model):
    observedAt: AwareDatetime
    freshness: Literal['fresh', 'stale', 'unknown']
    staleAfterSeconds: Count
    source: str

class S3ResourceExampleSize(Model):
    bytes: Count
    kind: str
    measuredAt: AwareDatetime
    source: str

class S3ResourceExampleDetailsLifecycleRulesItem(Model):
    id: Id
    prefix: str
    expirationDays: Count

class S3ResourceExampleBackupPolicy(Model):
    enabled: bool
    schedule: str | None
    timezone: str
    retentionDays: str | None
    lastSuccessfulBackupId: str | None
    lastRestoreTestAt: AwareDatetime | None

class S3ResourceExampleObservation(Model):
    observedAt: AwareDatetime
    freshness: Literal['fresh', 'stale', 'unknown']
    staleAfterSeconds: Count
    source: str

class ResourceBinding(Model):
    id: Id
    resourceId: Id
    applicationId: Id
    environmentId: Id
    serviceIds: list[Id]
    key: str
    accessGrantIds: list[Id]
    status: str
    createdAt: AwareDatetime
    revision: Count
    allowedActions: list[str]

class AccessGrantPrincipal(Model):
    id: Id
    name: str
    login: bool

class AccessGrantPermissionsItem(Model):
    scope: str
    name: str
    actions: list[str]

class DatabaseSchema(Model):
    id: Id
    resourceId: Id
    name: str
    ownerRoleName: str
    tableCount: Count
    allowedActions: list[str]

class DatabaseTableColumnsItem(Model):
    name: str
    dataType: str
    nullable: bool
    defaultExpression: str | None
    primaryKey: bool
    ordinal: Count

class DatabaseTableIndexesItem(Model):
    name: str
    columns: list[str]
    unique: bool
    method: str
    definition: str

class DatabaseTableObservation(Model):
    observedAt: AwareDatetime
    freshness: Literal['fresh', 'stale', 'unknown']
    staleAfterSeconds: Count
    source: str

class QueryResultColumnsItem(Model):
    name: str
    dataType: str

class QueryResultPage(Model):
    nextCursor: str | None
    hasMore: bool

class S3EntryChecksum(Model):
    algorithm: str
    value: str

class S3ConnectionConfig(Model):
    endpoint: str
    region: str
    addressingStyle: Literal['path', 'virtual-hosted']
    tlsVerify: bool
    credentialRef: str

class Backup(Model):
    id: Id
    resourceId: Id
    connectionId: Id
    name: str
    scope: str
    method: str
    status: str
    operationId: Id
    artifactId: Id
    sizeBytes: Count
    checksum: str
    startedAt: AwareDatetime | None
    finishedAt: AwareDatetime | None
    durationMs: Count | None
    expiresAt: AwareDatetime
    restorable: bool
    lastVerification: BackupLastVerification
    error: Error | None
    allowedActions: list[str]

class Multipart(Model):
    uploadId: str
    partSizeBytes: Count
    parts: list[MultipartPart]

class DataConnection(Model):
    id: Id
    kind: Literal['postgresql', 's3']
    name: str
    integrationId: str | None
    vpsId: Id
    status: str
    config: DataConnectionConfig | S3ConnectionConfig
    capabilities: list[str]
    lastCheckedAt: AwareDatetime
    error: Error | None
    revision: Count
    allowedActions: list[str]

    @model_validator(mode='after')
    def match_provider(self):
        expected = DataConnectionConfig if self.kind == 'postgresql' else S3ConnectionConfig
        if not isinstance(self.config, expected):
            raise ValueError('Connection kind and config must match')
        return self

class S3ResourceExampleDetails(Model):
    region: str
    endpoint: str
    access: str
    versioning: str
    lifecycleRules: list[S3ResourceExampleDetailsLifecycleRulesItem]
    objectCountEstimate: Count

class AccessGrant(Model):
    id: Id
    resourceId: Id
    kind: str
    principal: AccessGrantPrincipal
    purpose: str
    permissions: list[AccessGrantPermissionsItem]
    serviceIds: list[Id]
    secretId: Id
    status: str
    expiresAt: AwareDatetime | None
    lastRotatedAt: AwareDatetime
    createdAt: AwareDatetime
    revision: Count
    allowedActions: list[str]

class DatabaseTable(Model):
    id: Id
    resourceId: Id
    schemaId: Id
    name: str
    kind: str
    estimatedRowCount: Count
    sizeBytes: Count
    columns: list[DatabaseTableColumnsItem]
    indexes: list[DatabaseTableIndexesItem]
    observation: DatabaseTableObservation
    allowedActions: list[str]

class QueryResult(Model):
    id: Id
    resourceId: Id
    status: str
    columns: list[QueryResultColumnsItem]
    rows: list[list[JsonValue]]
    rowCount: Count
    limit: Count
    truncated: bool
    page: QueryResultPage
    durationMs: Count | None
    executedAt: AwareDatetime
    readOnly: bool
    timeoutMs: Count
    exportAvailable: bool
    warnings: list[JsonValue]
    error: Error | None

class S3Entry(Model):
    id: Id
    resourceId: Id
    kind: str
    key: str
    versionId: Id
    sizeBytes: Count
    contentType: str
    etag: str
    lastModifiedAt: AwareDatetime
    storageClass: str
    metadata: dict[str, str]
    checksum: S3EntryChecksum
    isLatest: bool
    allowedActions: list[str]

class DataResource(Model):
    id: Id
    kind: Literal['postgresql-database', 's3-bucket']
    connectionId: Id
    name: str
    projectId: Id
    environmentId: Id
    lifecycle: Literal['managed', 'discovered']
    status: str
    bindingIds: list[Id]
    size: DataResourceSize
    details: DataResourceDetails | S3ResourceExampleDetails
    backupPolicy: DataResourceBackupPolicy
    observation: DataResourceObservation
    revision: Count
    allowedActions: list[str]

    @model_validator(mode='after')
    def match_provider(self):
        expected = DataResourceDetails if self.kind == 'postgresql-database' else S3ResourceExampleDetails
        if not isinstance(self.details, expected):
            raise ValueError('Resource kind and details must match')
        return self

class S3ResourceExample(Model):
    id: Id
    kind: str
    connectionId: Id
    name: str
    projectId: Id
    environmentId: Id
    lifecycle: Literal['managed', 'discovered']
    status: str
    bindingIds: list[Id]
    size: S3ResourceExampleSize
    details: S3ResourceExampleDetails
    backupPolicy: S3ResourceExampleBackupPolicy
    observation: S3ResourceExampleObservation
    revision: Count
    allowedActions: list[str]

class Transfer(Model):
    id: Id
    kind: str
    resourceId: Id
    key: str
    status: str
    method: str
    url: str | None
    requiredHeaders: dict[str, str]
    sizeLimitBytes: Count
    multipart: Multipart | None
    expiresAt: AwareDatetime
    operationId: str | None
    error: Error | None

from .catalog import (Cluster as Cluster, Connection as Connection, Resource as Resource, Scope as Scope, AccessJob as AccessJob, InfraJob as InfraJob, DataAudit as DataAudit, PlacementPlan as PlacementPlan, BackupDestination as BackupDestination, ClusterBackupPolicy as ClusterBackupPolicy, ClusterBackup as ClusterBackup, BackupCopyState as BackupCopyState)

from .catalog import DataResult as DataResult, ResultColumn as ResultColumn

from .infrastructure_models import (NodeAssignment as NodeAssignment, DeploymentPlan as DeploymentPlan, InfrastructureJob as InfrastructureJob, BackupTarget as BackupTarget, BackupPolicy as BackupPolicy, BackupArtifact as BackupArtifact, ResourceGrant as ResourceGrant)

from .catalog import Name as _CatalogName
CatalogName = _CatalogName
