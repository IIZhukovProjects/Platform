from typing import Annotated

from platform_backend.common.models import Id, Model
from pydantic import Field, JsonValue, StrictInt


class RegisterConfig(Model):
    serviceId: Id
    environmentId: Id
    schema_: dict[str, JsonValue] = Field(alias="schema")


class PublishConfig(Model):
    expectedRevision: Annotated[StrictInt, Field(ge=0)]
    values: dict[str, JsonValue]


class RestoreConfig(Model):
    expectedRevision: Annotated[StrictInt, Field(ge=0)]
    revision: Annotated[StrictInt, Field(ge=1)]
