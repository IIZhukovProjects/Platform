from platform_backend.common.models import Model
from platform_backend.modules.documentation.models import SourceInput
from pydantic import Field


class UpdateSource(Model):
    revision: int = Field(ge=1)
    source: SourceInput


class DeleteSource(Model):
    revision: int = Field(ge=1)
