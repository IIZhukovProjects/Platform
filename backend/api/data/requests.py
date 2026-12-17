from typing import Annotated, Literal
import math
from platform_backend.modules.data.key_search import key_regex
from pydantic import Field, JsonValue, model_validator
from platform_backend.common.models import Model, Id
from platform_backend.modules.data.models import Scope
from platform_backend.modules.data.models import CatalogName as Name


class CreateCluster(Model):
    name: Name
    kind: Literal["postgresql", "s3", "kv"]
    engine: Literal["postgresql", "garage", "valkey", "s3-compatible"]
    management: Literal["managed", "external"]
    description: Annotated[str, Field(max_length=4096)] = ""
    profile: Literal["single", "replicated", "ha"] = "single"
    bindings: list[Scope] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def validate_engine(self):
        if (
            self.profile
            not in {
                "postgresql": {"single", "ha"},
                "s3": {"single", "replicated"},
                "kv": {"single", "ha"},
            }[self.kind]
        ):
            raise ValueError("Profile does not match storage kind")
        engines = {
            "postgresql": {"postgresql"},
            "s3": {"garage", "s3-compatible"},
            "kv": {"valkey"},
        }
        if self.engine not in engines[self.kind]:
            raise ValueError("Cluster kind and engine must match")
        return self


class EditCluster(Model):
    adminConnectionId: str | None = None
    name: Name | None = None
    description: Annotated[str, Field(max_length=4096)] | None = None


class Bindings(Model):
    bindings: list[Scope] = Field(max_length=100)


class CreateConnection(Model):
    clusterId: Id
    name: Name
    purpose: Literal["browsing-read", "browsing-write", "administration"]
    host: Annotated[
        str, Field(min_length=1, max_length=253, pattern=r"^[a-zA-Z0-9_.:-]+$")
    ]
    port: int = Field(default=5432, ge=1, le=65535)
    database: Name
    tlsMode: Literal["verify-full", "require", "disable"] = "verify-full"
    credentialRef: Id

    fallbackHosts: list[str] = Field(default_factory=list, max_length=16)
    sentinelHosts: list[str] = Field(default_factory=list, max_length=16)
    sentinelPort: int | None = Field(default=None, ge=1, le=65535)
    sentinelName: str | None = Field(default=None, max_length=128)
    region: Name = "garage"


class EditConnection(Model):
    name: Name | None = None
    credentialRef: Id | None = None


class CreateResource(Model):
    kind: Literal["postgresql-database", "s3-bucket", "kv-namespace"]
    name: Name
    readConnectionId: Id | None = None
    writeConnectionId: Id | None = None
    bindings: list[Scope] = Field(default_factory=list, max_length=100)


class EditResource(Model):
    readConnectionId: Id | None = None
    writeConnectionId: Id | None = None
    platformInternal: Literal[True] | None = None
    publicRead: bool | None = None


class Introspection(Model):
    tablesOnly: bool = False


class Query(Model):
    sql: Annotated[str, Field(min_length=1, max_length=65536)]
    params: list[JsonValue] = Field(default_factory=list, max_length=1000)
    write: bool = False
    limit: int = Field(default=200, ge=1, le=1000)
    timeoutMs: int = Field(default=30000, ge=100, le=30000)


class Rows(Model):
    schema_name: Name = Field(default="public", alias="schema")
    table: Name
    filters: dict[str, JsonValue] = Field(default_factory=dict, max_length=50)
    after: dict[str, JsonValue] | None = Field(default=None, max_length=20)
    cursor: str | None = Field(default=None, min_length=1, max_length=8192)
    limit: int = Field(default=200, ge=1, le=1000)

    @model_validator(mode='after')
    def one_continuation(self):
        if self.cursor is not None and self.after is not None:
            raise ValueError('Use cursor or after, not both')
        return self


class Change(Model):
    operation: Literal["insert", "update", "delete"]
    values: dict[str, JsonValue] = Field(default_factory=dict, max_length=200)
    key: dict[str, JsonValue] = Field(default_factory=dict, max_length=20)
    expected: dict[str, JsonValue] = Field(default_factory=dict, max_length=200)

    @model_validator(mode="after")
    def validate_change(self):
        if self.operation in ("insert", "update") and not self.values:
            raise ValueError("Insert/update require values")
        if self.operation in ("update", "delete") and (
            not self.key or not self.expected
        ):
            raise ValueError("Update/delete require key and expected old values")
        if self.operation == "delete" and self.values:
            raise ValueError("Delete does not accept new values")
        return self


class Mutations(Model):
    schema_name: Name = Field(default="public", alias="schema")
    table: Name
    changes: list[Change] = Field(min_length=1, max_length=100)


class ObjectList(Model):
    prefix: str = Field(default="", max_length=1024)
    cursor: str | None = Field(default=None, max_length=8192)
    limit: int = Field(default=200, ge=1, le=1000)


class ObjectPreview(Model):
    key: str = Field(min_length=1, max_length=1024)
    limitBytes: int = Field(default=65536, ge=1, le=1048576)


class ObjectMutation(Model):
    key: str = Field(min_length=1, max_length=1024)
    operation: Literal["put", "delete"]
    contentBase64: str = Field(default="", max_length=1400000)
    contentType: str = Field(default="application/octet-stream", max_length=256)
    expectedETag: str | None = Field(default=None, max_length=256)
    force: bool = False


class ObjectTransfer(Model):
    contentType: str = Field(
        default="application/octet-stream", max_length=256, pattern=r"^[^\r\n]+$"
    )
    expectedETag: str | None = Field(default=None, max_length=256)
    force: bool = False
    key: str = Field(min_length=1, max_length=1024)
    method: Literal["upload", "download"]
    maxBytes: int = Field(default=104857600, ge=1, le=5368709120)


class KeyScan(Model):
    cursor: int = Field(default=0, ge=0, le=2**64 - 1)
    pattern: str = Field(default="*", max_length=128)
    regex: str | None = Field(default=None, max_length=128)
    includeValues: bool = False
    limit: int = Field(default=100, ge=1, le=1000)

    @model_validator(mode="after")
    def validate_regex(self):
        if self.regex:
            key_regex(self.regex)
        return self


class KeyRead(Model):
    key: str = Field(min_length=1, max_length=1024)
    limit: int = Field(default=100, ge=1, le=1000)


class KeyMutation(Model):
    key: str = Field(min_length=1, max_length=1024)
    operation: Literal["replace", "delete"]
    type: Literal["string", "hash", "list", "set", "zset"] = "string"
    value: JsonValue = None
    expectedToken: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    ttlSeconds: int | None = Field(default=None, ge=0, le=315360000)
    keepTTL: bool = True

    @model_validator(mode="after")
    def typed_value(self):
        if self.operation == "delete":
            return self
        if self.type == "string" and (
            not isinstance(self.value, str) or len(self.value.encode()) > 65536
        ):
            raise ValueError("String value must be at most 64 KiB")
        if self.type in ("hash", "zset") and (
            not isinstance(self.value, dict) or not self.value or len(self.value) > 1000
        ):
            raise ValueError("Expected a non-empty mapping with at most 1000 items")
        if self.type in ("list", "set") and (
            not isinstance(self.value, list) or not self.value or len(self.value) > 1000
        ):
            raise ValueError("Expected a non-empty list with at most 1000 items")
        if self.type in ("list", "set", "hash"):
            values = self.value.values() if isinstance(self.value, dict) else self.value
            if any(not isinstance(v, str) or len(v.encode()) > 65536 for v in values):
                raise ValueError("Collection values must be strings up to 64 KiB")
        if self.type == "zset":
            try:
                valid = all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                    for v in self.value.values())
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError("Sorted-set scores must be finite numbers")
        return self


class PlanRequest(Model):
    vpsIds: list[str] = Field(default_factory=list, max_length=3)
    witnessVpsId: str | None = None
    zone: str | None = Field(default=None, max_length=128)
    cpu: float = Field(default=1, ge=0.25, le=64)
    memoryBytes: int = Field(default=1073741824, ge=134217728)
    diskBytes: int = Field(default=10737418240, ge=1073741824)
    backupTargetIds: list[str] = Field(default_factory=list, max_length=8)
    restoreBackupId: str | None = None

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.vpsIds)) != len(self.vpsIds) or len(
            set(self.backupTargetIds)
        ) != len(self.backupTargetIds):
            raise ValueError("Duplicate machine or backup target")
        if self.witnessVpsId and (len(self.vpsIds) != 2 or self.witnessVpsId in self.vpsIds):
            raise ValueError("A witness requires two distinct explicit data VPS")
        return self


class ApplyPlan(Model):
    specHash: str = Field(pattern=r"^[a-f0-9]{64}$")


class CreateBackupTarget(Model):
    name: Name
    kind: Literal["vps", "s3"] = "vps"
    vpsId: str | None = None
    resourceId: str | None = None
    directory: str = Field(default="default", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    prefix: str = Field(
        default="platform-backups",
        max_length=512,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_/-]*$",
    )

    @model_validator(mode="after")
    def destination(self):
        if self.kind == "vps":
            if not self.vpsId or self.resourceId:
                raise ValueError("VPS destination requires only vpsId")
        elif not self.resourceId or self.vpsId:
            raise ValueError("S3 destination requires only resourceId")
        if any(part in ("", ".", "..") for part in self.prefix.split("/")):
            raise ValueError("Invalid storage prefix")
        return self


class SetBackupPolicy(Model):
    enabled: bool = True
    hour: int = Field(default=3, ge=0, le=23)
    timezone: str = Field(default="UTC", max_length=128)
    keepLast: Literal[2, 3] = 3
    targetIds: list[str] = Field(min_length=1, max_length=8)


class CreateGrant(Model):
    name: Name
    access: Literal["read", "write"]


class RestorePlan(Model):
    targetClusterId: Id
    placement: PlanRequest


class Decommission(Model):
    confirmName: Name
    deleteData: bool = False


class BackupCopy(Model):
    targetId: Id
    allowLast: bool = False


class ResolveInfrastructure(Model):
    confirmName: Name


class RelocateData(Model):
    migrationId: Id
    nodeId: Id
    targetVpsId: Id
    nodeHash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    expectedRevision: Annotated[int, Field(ge=1)]
