import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.trace.v1.trace_pb2 import Status

from platform_backend.modules.observability.trace_sampling import SLOW_TRACE_NANOSECONDS, keep_trace


def trace(value=1):
    request = ExportTraceServiceRequest()
    trace_id = value.to_bytes(16, "big")
    root = request.resource_spans.add().scope_spans.add().spans.add(
        trace_id=trace_id, span_id=b"rootspan", start_time_unix_nano=1, end_time_unix_nano=2,
    )
    child = request.resource_spans.add().scope_spans.add().spans.add(
        trace_id=trace_id, span_id=b"childspn", parent_span_id=root.span_id,
        start_time_unix_nano=2, end_time_unix_nano=3,
    )
    return request, root, child


def test_default_keeps_an_apparently_complete_batch():
    request, _, _ = trace()
    assert keep_trace(request)
    assert not keep_trace(request, complete=True)


@pytest.mark.parametrize("value,expected", [(1, False), (16, True)])
def test_decision_is_stable_across_resource_order_and_does_not_change_spans(value, expected):
    request, _, _ = trace(value)
    payload = request.SerializeToString()
    assert keep_trace(request, complete=True) is expected
    assert request.SerializeToString() == payload
    reordered = ExportTraceServiceRequest(resource_spans=list(reversed(request.resource_spans)))
    assert keep_trace(reordered, complete=True) is expected


def test_normal_trace_fraction():
    assert 930 <= sum(keep_trace(trace(value)[0], complete=True) for value in range(1, 10_001)) <= 1070


@pytest.mark.parametrize("signal", ["status", "http", "http_legacy", "exception", "error_type", "grpc"])
def test_error_on_another_resource_retains_entire_trace(signal):
    request, _, child = trace()
    if signal == "status":
        child.status.code = Status.STATUS_CODE_ERROR
    elif signal == "exception":
        child.events.add(name="exception")
    elif signal == "error_type":
        child.attributes.add(key="error.type").value.string_value = "timeout"
    else:
        key, value = {
            "http": ("http.response.status_code", 500),
            "http_legacy": ("http.status_code", 504),
            "grpc": ("rpc.grpc.status_code", 14),
        }[signal]
        child.attributes.add(key=key).value.int_value = value
    payload = request.SerializeToString()
    assert keep_trace(request, complete=True)
    assert request.SerializeToString() == payload


def test_slow_threshold_is_inclusive_and_applies_to_whole_trace():
    request, _, child = trace()
    child.end_time_unix_nano = SLOW_TRACE_NANOSECONDS
    assert not keep_trace(request, complete=True)
    child.end_time_unix_nano += 1
    assert keep_trace(request, complete=True)


def test_normal_protocol_statuses_do_not_override_the_sample():
    request, root, child = trace()
    root.status.code = Status.STATUS_CODE_OK
    root.attributes.add(key="http.response.status_code").value.int_value = 200
    child.attributes.add(key="rpc.grpc.status_code").value.int_value = 0
    assert not keep_trace(request, complete=True)


def test_unknown_protocol_status_encoding_is_kept():
    request, root, _ = trace()
    root.attributes.add(key="http.response.status_code").value.string_value = "503"
    assert keep_trace(request, complete=True)


@pytest.mark.parametrize("field,value", [
    ("trace_id", b"\x02" * 16),
    ("trace_id", b"\x00" * 16),
    ("span_id", b"rootspan"),
    ("span_id", b"x"),
    ("parent_span_id", b""),
    ("parent_span_id", b"unknown!"),
    ("parent_span_id", b"childspn"),
    ("start_time_unix_nano", 0),
    ("end_time_unix_nano", 1),
    ("dropped_attributes_count", 1),
    ("dropped_events_count", 1),
])
def test_uncertain_batches_are_kept_even_with_completion_asserted(field, value):
    request, _, child = trace()
    setattr(child, field, value)
    assert keep_trace(request, complete=True)


def test_empty_batch_is_kept():
    assert keep_trace(ExportTraceServiceRequest(), complete=True)


def test_root_arrival_is_not_completion_when_an_error_span_can_arrive_late():
    request, _, child = trace()
    root_only = ExportTraceServiceRequest(resource_spans=[request.resource_spans[0]])
    assert keep_trace(root_only)
    child.status.code = Status.STATUS_CODE_ERROR
    assert keep_trace(request, complete=True)


@pytest.mark.parametrize("code", [400, 404, 429, 499])
def test_http_error_without_explicit_span_status_is_retained(code):
    request, _, child = trace()
    child.attributes.add(key="http.response.status_code").value.int_value = code
    assert keep_trace(request, complete=True)
