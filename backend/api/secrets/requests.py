from typing import Annotated
from pydantic import Field, SecretStr, model_validator
from platform_backend.common.models import Model
from platform_backend.modules.secrets.models import Availability

Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r".*\S.*")]
Value = Annotated[SecretStr, Field(min_length=1, max_length=65536)]


class CreateSecret(Model):
    name: Name
    description: Annotated[str, Field(max_length=4096)] = ""
    bindings: list[Availability] = Field(default_factory=list, max_length=100)
    value: Value


class UpdateSecret(Model):
    name: Name | None = None
    description: Annotated[str, Field(max_length=4096)] | None = None
    bindings: list[Availability] | None = Field(default=None, max_length=100)
    value: Value | None = None

    @model_validator(mode="after")
    def nonempty(self):
        if not self.model_fields_set or any(
            getattr(self, key) is None for key in self.model_fields_set
        ):
            raise ValueError("Provide at least one non-null change")
        return self


class RevealSecret(Model):
    version: int | None = Field(default=None, ge=1)
