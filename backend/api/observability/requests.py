from typing import Annotated, Literal

from platform_backend.common.models import Id, Model
from platform_backend.modules.observability.models import ZonePlacement
from pydantic import Field, StringConstraints


class CreateZone(Model):
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
    ]
    primary: ZonePlacement
    recovery: ZonePlacement | None = None


class AssignZone(Model):
    zoneId: Id


class JournalBackupPlacement(Model):
    site: Literal["primary", "recovery"]
    target: ZonePlacement


class JournalBackupRequest(JournalBackupPlacement):
    includeHistory: bool = False


class JournalRestoreRequest(Model):
    site: Literal["primary", "recovery"]
    replaceHistory: bool = False


class JournalBackupScheduleRequest(JournalBackupPlacement):
    enabled: bool = True


class MetricsQuery(Model):
    query: Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class MetricsRangeQuery(MetricsQuery):
    start: Annotated[int, Field(ge=0, lt=10**12)]
    end: Annotated[int, Field(ge=0, lt=10**12)]
    step: Annotated[int, Field(ge=1, le=86400)]


class LogsQuery(MetricsQuery):
    start: Annotated[int, Field(ge=0, lt=10**19)]
    end: Annotated[int, Field(ge=0, lt=10**19)]
    limit: Annotated[int, Field(ge=1, le=100)] = 50


class ConfigureHostCollector(Model):
    enabled: bool = True
    generation: Annotated[int, Field(ge=0)]
