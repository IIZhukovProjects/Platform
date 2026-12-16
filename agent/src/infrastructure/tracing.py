"""W3C trace context and bounded, asynchronous delivery to a private OTLP gateway."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from http.client import HTTPConnection, HTTPException
from time import time

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

propagation = TraceContextTextMapPropagator()
active_runtime = ContextVar("platform_trace_runtime", default=None)
process_runtime = None


@dataclass(frozen=True)
class TraceTarget:
    host: str
    port: int
    token: str = field(repr=False)
    expires: int


class GatewayExporter(SpanExporter):
    def __init__(self, targets, *, export_context=None):
        self.targets = targets
        self.export_context = export_context

    def export(self, spans):
        targets, attributes = (
            self.export_context() if self.export_context else (self.targets(), ())
        )
        if not targets:
            return SpanExportResult.FAILURE
        message = encode_spans(spans)
        if attributes:
            for group in message.resource_spans:
                existing = {
                    attribute.key: attribute for attribute in group.resource.attributes
                }
                for key, value in attributes:
                    attribute = existing.get(key)
                    if attribute is None:
                        attribute = group.resource.attributes.add(key=key)
                    attribute.value.string_value = value
        payload = message.SerializeToString()
        for target in targets:
            if target.expires <= time():
                continue
            conn = HTTPConnection(target.host, target.port, timeout=3)
            try:
                conn.request(
                    "POST",
                    "/v1/traces",
                    payload,
                    {
                        "Content-Type": "application/x-protobuf",
                        "Authorization": "Bearer " + target.token,
                    },
                )
                response = conn.getresponse()
                if 200 <= response.status < 300:
                    return SpanExportResult.SUCCESS
            except (OSError, HTTPException):
                pass
            finally:
                conn.close()
        return SpanExportResult.FAILURE


class Tracing:
    def __init__(
        self,
        service,
        targets,
        instance=None,
        *,
        processor=None,
        export_context=None,
        batch_delay_ms=1000,
    ):
        attributes = {"service.name": service}
        if instance:
            attributes["service.instance.id"] = instance
        self.targets = targets
        self.provider = TracerProvider(
            resource=Resource(attributes),
            shutdown_on_exit=False,
        )
        self.provider.add_span_processor(
            processor
            or BatchSpanProcessor(
                GatewayExporter(targets, export_context=export_context),
                max_queue_size=4096,
                max_export_batch_size=128,
                schedule_delay_millis=batch_delay_ms,
            )
        )
        self.tracer = self.provider.get_tracer("platform")

    def close(self):
        self.provider.shutdown()


def install_process_runtime(runtime):
    global process_runtime
    process_runtime = runtime


def tracing_active():
    return (active_runtime.get() or process_runtime) is not None


def current_traceparent():
    if not trace.get_current_span().get_span_context().trace_flags.sampled:
        return None
    carrier = {}
    propagation.inject(carrier)
    return carrier.get("traceparent")


@contextmanager
def span(name, kind=SpanKind.CLIENT, attributes=None, *, parent=None, root=False):
    runtime = active_runtime.get() or process_runtime
    if not runtime or (
        not root
        and parent is None
        and not trace.get_current_span().get_span_context().trace_flags.sampled
    ):
        yield trace.INVALID_SPAN
        return
    with runtime.tracer.start_as_current_span(
        name,
        context=parent,
        kind=kind,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except Exception as exc:
            current.set_attribute("error.type", type(exc).__name__)
            current.set_status(Status(StatusCode.ERROR))
            raise


@contextmanager
def job_span(name, identity, traceparent):
    if not traceparent:
        yield trace.INVALID_SPAN
        return
    with span(
        name,
        SpanKind.CONSUMER,
        {"platform.operation.id": identity},
        parent=propagation.extract({"traceparent": traceparent}),
    ) as current:
        yield current


class TraceMiddleware:
    def __init__(self, app, runtime, *, only_propagated=False):
        self.app, self.runtime, self.only_propagated = app, runtime, only_propagated

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] not in ("http", "websocket")
            or scope.get("path") == "/v1/telemetry/traces"
        ):
            await self.app(scope, receive, send)
            return
        headers = {
            key.decode("ascii"): value.decode("latin-1")
            for key, value in scope["headers"]
            if key == b"traceparent"
        }
        parent = propagation.extract(headers)
        if (
            self.only_propagated
            and not trace.get_current_span(parent).get_span_context().is_valid
        ):
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "WEBSOCKET")
        attributes = {"http.request.method": method}
        token = active_runtime.set(self.runtime)
        try:
            if self.only_propagated and not self.runtime.targets():
                await self.app(scope, receive, send)
                return
            with span(
                method, SpanKind.SERVER, attributes, parent=parent, root=True
            ) as current:

                async def traced_send(message):
                    if message["type"] in (
                        "http.response.start",
                        "websocket.accept",
                        "websocket.http.response.start",
                    ):
                        status = message.get("status", 101)
                        current.set_attribute("http.response.status_code", status)
                        if status >= 500:
                            current.set_status(Status(StatusCode.ERROR))
                        response_headers = [
                            (key, value)
                            for key, value in message.get("headers", ())
                            if key.lower() != b"x-trace-id"
                        ]
                        for key, value in response_headers:
                            if key.lower() == b"x-request-id":
                                current.set_attribute(
                                    "platform.request.id", value.decode("latin-1")
                                )
                        trace_id = current.get_span_context().trace_id
                        if trace_id:
                            response_headers.append(
                                (b"x-trace-id", f"{trace_id:032x}".encode())
                            )
                        await send({**message, "headers": response_headers})
                    else:
                        await send(message)

                try:
                    await self.app(scope, receive, traced_send)
                finally:
                    route = scope.get("route")
                    route_path = getattr(route, "path_format", None) or getattr(
                        route, "path", None
                    )
                    if route_path:
                        current.set_attribute("http.route", route_path)
                        current.update_name(f"{method} {route_path}")
        finally:
            active_runtime.reset(token)


def trace_call(name, kind=SpanKind.CLIENT):
    def decorate(function):
        @wraps(function)
        def traced(*args, **kwargs):
            with span(name, kind):
                return function(*args, **kwargs)

        return traced

    return decorate
