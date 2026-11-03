from platform_backend.common.models import ReadModel
from platform_backend.api.common.models import Reference
from platform_backend.modules.observability.models import MetricSeries

class MetricEntities(ReadModel):
    metricSeries: dict[str, MetricSeries]

class MetricSeriesList(ReadModel):
    data: list[Reference]
    entities: MetricEntities
    meta: dict
