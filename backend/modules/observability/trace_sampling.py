"""Whole-trace retention policy for a trusted producer or durable assembler."""

from collections import defaultdict
from hashlib import sha256

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.trace.v1.trace_pb2 import Span, Status


SLOW_TRACE_NANOSECONDS = 2_000_000_000
_NORMAL_TRACE_CUTOFF = (1 << 64) // 10
_HTTP_STATUS_KEYS = frozenset(("http.response.status_code", "http.status_code"))


def _must_keep_span(span: Span) -> bool:
    if span.status.code not in (Status.STATUS_CODE_OK, Status.STATUS_CODE_UNSET):
        return True
    if span.dropped_attributes_count or span.dropped_events_count:
        return True
    if any(event.name == "exception" for event in span.events):
        return True

    for attribute in span.attributes:
        if attribute.key == "error.type":
            return True
        if attribute.key in _HTTP_STATUS_KEYS and (
            attribute.value.WhichOneof("value") != "int_value"
            or not 100 <= attribute.value.int_value < 400
        ):
            return True
        if attribute.key == "rpc.grpc.status_code" and (
            attribute.value.WhichOneof("value") != "int_value" or attribute.value.int_value != 0
        ):
            return True
    return False


def keep_trace(request: ExportTraceServiceRequest, *, complete: bool = False) -> bool:
    """Decide whether to keep the entire unchanged request for both destinations.

    Keep errors and traces spanning at least two seconds from the earliest
    span start to the latest span end. Keep 10% of the remaining traces by ID.
    The caller must establish completion for one authenticated tenant and trace
    ID from its production or assembly protocol. A root span and a connected
    parent graph provide structural checks only. An ordinary OTLP batch does
    not establish completion. Keep all data when completion is unknown.
    """
    if complete is not True:
        return True

    trace_id = None
    start = end = 0
    span_ids = set()
    children = defaultdict(list)
    spans = (span for resource in request.resource_spans
             for scope in resource.scope_spans for span in scope.spans)
    for span in spans:
        if (
            len(span.trace_id) != 16 or span.trace_id == b"\x00" * 16
            or len(span.span_id) != 8 or span.span_id == b"\x00" * 8
            or span.span_id in span_ids
            or not 0 < span.start_time_unix_nano <= span.end_time_unix_nano
            or _must_keep_span(span)
        ):
            return True
        if trace_id is None:
            trace_id = span.trace_id
            start = span.start_time_unix_nano
        elif span.trace_id != trace_id:
            return True
        start = min(start, span.start_time_unix_nano)
        end = max(end, span.end_time_unix_nano)
        if end - start >= SLOW_TRACE_NANOSECONDS:
            return True
        span_ids.add(span.span_id)
        children[span.parent_span_id].append(span.span_id)

    if trace_id is None or len(children[b""]) != 1:
        return True
    # Each ID occurs once. A missing parent or a disconnected cycle is never
    # reached from the only root and makes the batch ineligible for dropping.
    walk = children[b""].copy()
    visited = 0
    while walk:
        visited += 1
        walk.extend(children.get(walk.pop(), ()))
    if visited != len(span_ids):
        return True

    return int.from_bytes(sha256(trace_id).digest()[:8], "big") < _NORMAL_TRACE_CUTOFF
