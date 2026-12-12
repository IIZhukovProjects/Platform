from pydantic import SecretStr, field_validator, model_validator
from typing import Annotated, Literal

from platform_backend.common.models import Id, Model
from platform_backend.modules.observability.models import TelegramTokenSecretRef, ZonePlacement
from pydantic import Field, StringConstraints


class CreateZone(Model):
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
    ]
    primary: ZonePlacement
    recovery: ZonePlacement | None = None
    ingestionMode: Literal['two-receipt', 'available-site'] = 'two-receipt'


class ConfigureZone(Model):
    expectedRevision: int = Field(ge=1)
    recovery: ZonePlacement
    ingestionMode: Literal['two-receipt', 'available-site']
    storageRecoveryOnly: bool = Field(default=False, strict=True)


class RetryZoneDeployment(Model):
    expectedGeneration: Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)] | None = None
    advanceBeyondFence: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)] | None = None

    @model_validator(mode='after')
    def paired_floor(self):
        if (self.expectedGeneration is None) != (self.advanceBeyondFence is None):
            raise ValueError('expectedGeneration and advanceBeyondFence must be supplied together')
        return self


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


class ConfigureMonitoring(Model):
    vpsId: str
    platformProjectId: str | None = None
    platformApiVpsIds: list[Id] = Field(default_factory=list, max_length=32)
    revision: int = Field(ge=0)
    telegramToken: SecretStr | None = None
    telegramTokenSecretRef: TelegramTokenSecretRef | None = None
    telegramChatId: str | None = Field(default=None, pattern=r"^-?[1-9][0-9]{0,19}$")

    @field_validator("telegramToken")
    @classmethod
    def valid_bot_token(cls, value):
        import re
        if value is not None and not re.fullmatch(r"[1-9][0-9]{0,19}:[A-Za-z0-9_-]{20,120}", value.get_secret_value()):
            raise ValueError("Invalid Telegram bot token")
        return value

    @model_validator(mode="after")
    def one_token_source(self):
        if (self.telegramToken is None) == (self.telegramTokenSecretRef is None):
            raise ValueError("Provide either telegramToken or telegramTokenSecretRef")
        if self.telegramToken is not None and self.telegramChatId is None:
            raise ValueError("Provide telegramChatId with telegramToken")
        return self
