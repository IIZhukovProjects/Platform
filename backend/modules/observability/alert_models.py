"""Project metric rules and their current evaluation state."""

from typing import Annotated, Literal

from platform_backend.common.models import Model
from pydantic import Field, FiniteFloat, StringConstraints
from .models import ProjectObservabilityZone

Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
Expression = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)
]


class AlertDefinition(Model):
    name: Name
    query: Expression
    comparison: Literal["gt", "gte", "lt", "lte"]
    threshold: FiniteFloat
    forSeconds: int = Field(default=120, ge=0, le=86400)
    intervalSeconds: int = Field(default=60, ge=30, le=3600)
    enabled: bool = True


class AlertRule(AlertDefinition):
    id: str
    projectId: str
    revision: int
    state: Literal["normal", "pending", "firing"]
    evaluation: Literal["waiting", "ok", "no-data", "error"]
    evaluatedAt: float | None
    value: FiniteFloat | None


class AlertSummary(Model):
    enabled: bool
    id: str
    projectId: str
    name: str
    state: Literal["normal", "pending", "firing"]
    evaluation: Literal["waiting", "ok", "no-data", "error"]
    evaluatedAt: float | None
    value: FiniteFloat | None


class ProjectMonitor(Model):
    projectId: str
    projectName: str
    assignment: ProjectObservabilityZone | None
    alerts: list[AlertSummary]
