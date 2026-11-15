from datetime import UTC, datetime
from threading import Event
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.observability import host_metrics
from platform_backend.modules.observability.models import MetricWidgetDefinition
from platform_backend.modules.observability.otlp_journal import Journal
from platform_backend.modules.observability.repository import metric_widgets
from platform_backend.modules.observability.widgets import Widgets


def test_widget_authorization_revision_and_tenant():
    engine = create_engine("sqlite://")
    metric_widgets.create(engine)
    requests = []

    def assignment(actor, project):
        actor.require("observability.read", [project])
        return SimpleNamespace(zoneId="zone")

    def execute(actor, project, route, params):
        assignment(actor, project)
        requests.append((project, route, params))
        return {"status": "success"}

    service = Widgets(
        SimpleNamespace(
            zones=SimpleNamespace(
                repository=SimpleNamespace(engine=engine), assignment=assignment
            ),
            execute=execute,
        )
    )
    viewer = Principal("viewer", False, (("project", "a", ("observability.read",)),))
    editor = Principal(
        "editor",
        False,
        (("project", "a", ("observability.read", "observability.widgets.manage")),),
    )
    spec = MetricWidgetDefinition(title="Requests", query="up", kind="value")
    widget = service.save(editor, "a", spec)
    assert service.list(viewer, "a") == [widget]
    assert service.evaluate(viewer, "a", widget.id) == {"status": "success"}
    assert requests == [("a", "metrics", {"query": "up"})]
    with pytest.raises(DomainError):
        service.list(viewer, "b")
    with pytest.raises(DomainError):
        service.save(viewer, "a", spec)
    changed = service.save(editor, "a", spec, widget.id, widget.revision)
    assert changed.revision == 2
    with pytest.raises(DomainError):
        service.remove(editor, "a", widget.id, 1)
    service.remove(editor, "a", widget.id, 2)
    assert service.list(viewer, "a") == []


def test_prometheus_samples_have_exact_host_scope_and_drop_invalid_values():
    expressions = host_metrics.expressions('test"host')
    assert len(expressions) == 3
    assert all(
        r'platform_vps_id="test\"host"' in query for query, _ in expressions.values()
    )
    assert host_metrics.point([0, "1"]) == (datetime(1970, 1, 1, tzinfo=UTC), 1.0)
    assert host_metrics.point([0, "NaN"]) is None
    assert host_metrics.point(None) is None


def test_permanent_otlp_failure_does_not_block_other_batches(tmp_path):
    journal = Journal(tmp_path / "journal.sqlite")
    journal.append("tenant", "/v1/metrics", b"old")
    journal.append("tenant", "/v1/metrics", b"fresh")
    stop = Event()

    def forward(route, tenant, data):
        if data == b"old":
            return 400, b"bad timestamp"
        stop.set()
        return 200, b""

    journal.run("/v1/metrics", forward, stop)
    with journal.connection() as connection:
        states = connection.execute(
            "SELECT body, delivered_at IS NOT NULL, rejected_at IS NOT NULL FROM receipts ORDER BY body"
        ).fetchall()
    assert states == [(b"fresh", 1, 0), (b"old", 0, 1)]
