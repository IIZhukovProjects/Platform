from platform_backend.common.models import Model
from platform_backend.modules.traffic.models import PoolSpec
from pydantic import Field


class UpdatePool(Model):
    revision: int = Field(ge=1)
    spec: PoolSpec


class ImportPool(Model):
    revision: int = Field(ge=1)
    content: str = Field(min_length=1, max_length=524288)


class DeletePool(Model):
    revision: int = Field(ge=1)
