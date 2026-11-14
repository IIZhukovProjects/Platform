"""Project-scoped PromQL widget definitions and evaluation."""

import time
from uuid import uuid4

from platform_backend.common.errors import DomainError

from .models import MetricWidget
from .repository import MetricWidgetRepository


class Widgets:
    def __init__(self, queries):
        self.queries = queries
        self.repository = MetricWidgetRepository(queries.zones.repository.engine)

    def list(self, actor, project_id):
        self.queries.zones.assignment(actor, project_id)
        return self.repository.list(project_id)

    def get(self, actor, project_id, widget_id):
        widget = next(
            (row for row in self.list(actor, project_id) if row.id == widget_id), None
        )
        if widget is None:
            raise DomainError("not_found", "Metric widget not found")
        return widget

    def save(self, actor, project_id, definition, widget_id=None, revision=None):
        actor.require("observability.widgets.manage", [project_id])
        if widget_id:
            self.get(actor, project_id, widget_id)
        else:
            self.queries.zones.assignment(actor, project_id)
        return self.repository.save(
            MetricWidget(
                id=widget_id or "widget_" + uuid4().hex,
                projectId=project_id,
                revision=1 if revision is None else revision + 1,
                **definition.model_dump(),
            ),
            previous=revision,
        )

    def remove(self, actor, project_id, widget_id, revision):
        actor.require("observability.widgets.manage", [project_id])
        self.get(actor, project_id, widget_id)
        self.repository.remove(project_id, widget_id, revision)

    def evaluate(self, actor, project_id, widget_id):
        widget = self.get(actor, project_id, widget_id)
        parameters = {"query": widget.query}
        if widget.kind == "value":
            return self.queries.execute(actor, project_id, "metrics", parameters)
        now = int(time.time())
        parameters.update(start=now - widget.seconds, end=now, step=widget.step)
        return self.queries.execute(actor, project_id, "metrics/range", parameters)
