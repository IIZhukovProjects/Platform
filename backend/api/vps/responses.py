from pydantic import JsonValue
from platform_backend.common.models import ReadModel
from platform_backend.api.common.models import Reference
from platform_backend.modules.vps.models import AgentView, ConfigurationView


class AgentEntities(ReadModel):
    agents: dict[str, AgentView]


class AgentList(ReadModel):
    data: list[Reference]
    entities: AgentEntities
    meta: dict[str, JsonValue]


class ConfigurationHistory(ReadModel):
    items: list[ConfigurationView]
