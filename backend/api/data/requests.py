"""HTTP input models."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator
from platform_backend.common.models import Count, Error, Health, Id, MissingMetric, Model, OperationStatus, Ratio


class PostTablesIdRowsReadInputFiltersItem(Model):
    column: str
    operator: str
    value: JsonValue

class PostTablesIdRowsReadInputSortItem(Model):
    column: str
    direction: str

class PostTablesIdRowsReadInput(Model):
    columns: list[str]
    filters: list[PostTablesIdRowsReadInputFiltersItem]
    sort: list[PostTablesIdRowsReadInputSortItem]
    cursor: str | None = None
    limit: Count

class PostResourcesIdQueriesInput(Model):
    sql: str
    parameters: dict[str, JsonValue]
    limit: Count
    timeoutMs: Count

class PostQueryResultsIdExportsInput(Model):
    format: Literal['csv']
    columns: list[str]

class PostResourcesIdDownloadsInput(Model):
    key: str
    versionId: Id | None = None

class PostResourcesIdUploadsInput(Model):
    key: str
    contentType: str
    sizeBytes: Count
    checksum: str

class PostTransfersIdPartsInput(Model):
    partNumbers: list[int]

class PostTransfersIdCompleteInputPartsItem(Model):
    partNumber: int
    etag: str

class PostTransfersIdCompleteInput(Model):
    parts: list[PostTransfersIdCompleteInputPartsItem]

class PostTransfersIdAbortInput(Model):
    pass

class PostDataConnectionsInput(Model):
    kind: str
    name: str
    vpsId: Id | None = None
    config: dict[str, JsonValue]
    credentialRef: str

class PatchDataConnectionsIdInput(Model):
    name: str | None = None
    config: dict[str, JsonValue] | None = None
    credentialRef: str | None = None

class PostDataConnectionsIdCheckInput(Model):
    pass

class PostResourcesInput(Model):
    kind: str
    connectionId: Id
    name: str
    projectId: Id
    environmentId: Id
    details: dict[str, JsonValue]

class PostResourcesIdAdoptInput(Model):
    confirmed: Literal[True]

class PatchResourcesIdInput(Model):
    backupPolicy: dict[str, JsonValue] | None = None
    details: dict[str, JsonValue] | None = None

class PostResourceBindingsInput(Model):
    resourceId: Id
    environmentId: Id
    serviceIds: list[Id]
    key: str
    accessGrantIds: list[Id]

class DeleteResourceBindingsIdInput(Model):
    pass

class PostAccessGrantsInput(Model):
    resourceId: Id
    principalName: str
    purpose: str
    permissions: list[dict[str, JsonValue]]
    serviceIds: list[Id]
    secretName: str

class PostAccessGrantsIdRotateInput(Model):
    reason: str

class PostAccessGrantsIdRevokeInput(Model):
    reason: str

class PostResourcesIdBackupsInput(Model):
    method: str
    reason: str

class PostResourcesIdDeletionPlansInput(Model):
    pass

class DeleteResourcesIdInput(Model):
    planId: Id
    confirmName: str

class PostResourcesIdObjectsDeletePlanInputObjectsItem(Model):
    key: str
    versionId: Id | None = None

class PostResourcesIdObjectsDeletePlanInput(Model):
    objects: list[PostResourcesIdObjectsDeletePlanInputObjectsItem]

class PostResourcesIdObjectsDeleteInput(Model):
    planId: Id
    confirmed: Literal[True]

class PatchResourceBindingsIdInput(Model):
    serviceIds: list[Id] | None = None
    accessGrantIds: list[Id] | None = None

class PostBackupsIdRestorePlansInput(Model):
    targetConnectionId: Id
    targetDatabaseName: str

class PostBackupsIdRestoresInput(Model):
    planId: Id
    confirmed: Literal[True]
