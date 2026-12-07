import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from common import tracing


@pytest.fixture
def spans(monkeypatch):
    """Route spans into memory instead of an exporter."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "tracer", provider.get_tracer("test"))
    return exporter


def by_name(exporter):
    return {span.name: span for span in exporter.get_finished_spans()}


def test_a_stage_continues_the_trace_found_in_the_message_headers(spans):
    with tracing.root_span("job.submit", "job-1"):
        headers = tracing.headers_for_publish()          # what rabbit.publish puts on the message
    with tracing.stage_span("media.process", headers, "job-1", queue="media", attempt=1):
        pass

    got = by_name(spans)
    assert got["media.process"].context.trace_id == got["job.submit"].context.trace_id
    assert got["media.process"].parent.span_id == got["job.submit"].context.span_id
    assert got["media.process"].attributes["job.id"] == "job-1"
    assert got["media.process"].attributes["attempt"] == 1


def test_headers_survive_as_bytes_or_as_text(spans):
    with tracing.root_span("job.submit", "job-1"):
        headers = tracing.headers_for_publish()
    as_bytes = {key: value.encode() for key, value in headers.items()}
    with tracing.stage_span("a", as_bytes, "job-1"):
        pass
    with tracing.stage_span("b", headers, "job-1"):
        pass
    got = by_name(spans)
    assert got["a"].context.trace_id == got["b"].context.trace_id == got["job.submit"].context.trace_id


def test_the_roles_request_is_a_new_trace_linked_to_the_first_one(spans):
    with tracing.root_span("job.submit", "job-1"):
        first = tracing.traceparent_now()                # stored on the job row
    with tracing.linked_span("roles.confirm", first, "job-1"):
        pass

    got = by_name(spans)
    roles = got["roles.confirm"]
    assert roles.context.trace_id != got["job.submit"].context.trace_id
    assert roles.parent is None
    assert [link.context.trace_id for link in roles.links] == [got["job.submit"].context.trace_id]
    assert roles.attributes["job.id"] == "job-1"


@pytest.mark.parametrize("carrier", [None, {}, {"traceparent": None}, {"traceparent": "not-a-traceparent"}])
def test_missing_or_broken_trace_context_just_starts_a_trace(spans, carrier):
    with tracing.stage_span("media.process", carrier, "job-1"):
        pass
    [span] = spans.get_finished_spans()
    assert span.parent is None


def test_a_roles_request_with_no_first_trace_starts_one_without_links(spans):
    with tracing.linked_span("roles.confirm", None, "job-1"):
        pass
    [span] = spans.get_finished_spans()
    assert span.parent is None and not span.links


def test_a_failure_is_recorded_by_class_only_never_by_message(spans):
    with pytest.raises(RuntimeError), tracing.stage_span("media.process", None, "job-1"):
        raise RuntimeError("Deepgram said: private transcript text")
    [span] = spans.get_finished_spans()
    assert span.status.status_code.name == "ERROR"
    assert span.status.description == "RuntimeError"
    assert span.events == ()
    assert "private" not in str(span.attributes)


def test_the_first_span_can_carry_the_http_request_attributes_new_relic_names_traces_by(spans):
    route = {"http.request.method": "POST", "http.route": "/sessions"}
    with tracing.root_span("job.submit", "job-1", **route):
        pass
    assert by_name(spans)["job.submit"].attributes["http.route"] == "/sessions"


def test_a_queue_consumer_span_carries_the_standard_messaging_attributes(spans):
    with tracing.stage_span("analysis.process", {}, "job-1", queue="analyze", attempt=1):
        pass
    attributes = by_name(spans)["analysis.process"].attributes
    assert attributes["messaging.system"] == "rabbitmq"
    assert attributes["messaging.destination.name"] == "analyze"
    assert attributes["queue"] == "analyze"  # our own attribute stays too
