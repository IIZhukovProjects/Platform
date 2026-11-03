from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, JsonValue


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


Id = Annotated[str, Field(min_length=1, max_length=256)]
Count = Annotated[int, Field(ge=0)]
Ratio = Annotated[float, Field(ge=0, le=1)]
Health = Literal["healthy", "degraded", "unhealthy", "unknown"]
OperationStatus = Literal["queued", "running", "succeeded", "failed", "cancel_requested", "cancelled", "needs_attention"]


class Error(Model):
    code: str
    message: str
    retryable: bool
    details: dict[str, JsonValue] = Field(default_factory=dict)


class MissingMetric(Model):
    metric: str
    reason: str


class ReadModel(BaseModel):
    model_config = ConfigDict(extra='forbid')
