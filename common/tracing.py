"""OpenTelemetry for the API and the workers: setup, and trace context carried in RabbitMQ headers.

How a job is traced
- Stages chained by queue messages share one trace: the publisher's active span context is put in
  the message's `traceparent` header (W3C Trace Context), and the consumer's span becomes its child.
- The roles confirmation is a new API request that arrives after a human pause, so it starts a new
  trace with a *link* to the job's first trace (stored on the job row). Analysis then continues in it.
- Every span carries `job.id`, so one job can be found across traces: job.id = '...' in New Relic.

Spans carry ids, queue names, attempt numbers, cache results and counts, never transcript text,
API keys or clip links. Exceptions are recorded by class name only (their messages can quote bodies).
"""

import json
import os
import sys
from contextlib import contextmanager

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor
from opentelemetry.trace import Link, SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_propagator = TraceContextTextMapPropagator()
tracer = trace.get_tracer("sessions-lens")
_provider: TracerProvider | None = None


def _one_line(span) -> str:
    """Console output for local checks: one JSON line per finished span."""
    context = span.get_span_context()
    return json.dumps({
        "span": span.name, "service": span.resource.attributes.get("service.name"),
        "trace": format(context.trace_id, "032x"), "id": format(context.span_id, "016x"),
        "parent": format(span.parent.span_id, "016x") if span.parent else None,
        "links": [format(link.context.trace_id, "032x") for link in span.links],
        "attributes": dict(span.attributes), "status": span.status.status_code.name,
    }) + "\n"


def setup(service_name: str) -> None:
    """Start exporting spans. With NEW_RELIC_LICENSE_KEY set they go to New Relic over OTLP/HTTP;
    TRACE_CONSOLE=1 also prints them (for local checks). With neither, spans are made and dropped."""
    global _provider
    _provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    key = os.environ.get("NEW_RELIC_LICENSE_KEY")
    if key:
        base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "https://otlp.nr-data.net"
        _provider.add_span_processor(BatchSpanProcessor(
            OTLPSpanExporter(endpoint=f"{base.rstrip('/')}/v1/traces", headers={"api-key": key})
        ))
    if os.environ.get("TRACE_CONSOLE"):
        _provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter(out=sys.stdout, formatter=_one_line)))
    trace.set_tracer_provider(_provider)


def shutdown() -> None:
    """Send what is still buffered; call when the service stops."""
    if _provider is not None:
        _provider.shutdown()


def headers_for_publish() -> dict:
    """The traceparent header for the currently active span; empty when there is none."""
    carrier: dict = {}
    _propagator.inject(carrier)
    return carrier


def traceparent_now() -> str | None:
    return headers_for_publish().get("traceparent")


def _context_from(carrier) -> otel_context.Context:
    clean = {k: (v.decode() if isinstance(v, bytes) else v) for k, v in (carrier or {}).items()}
    return _propagator.extract(clean)


@contextmanager
def _span(name: str, job_id: str, context, kind, links=(), **attributes):
    attributes = {k: v for k, v in attributes.items() if v is not None}
    with tracer.start_as_current_span(
        name, context=context, kind=kind, links=list(links), attributes={"job.id": job_id, **attributes},
        record_exception=False, set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except Exception as error:
            span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            raise


def stage_span(name: str, carrier, job_id: str, **attributes):
    """A span that continues the trace found in `carrier` (message headers, or {"traceparent": ...}).

    With a `queue` attribute it is a message consumer: the standard messaging attributes are added so
    New Relic names it after the queue instead of "unknown"."""
    if attributes.get("queue"):
        attributes = {"messaging.system": "rabbitmq", "messaging.destination.name": attributes["queue"],
                      "messaging.operation": "process", **attributes}
    return _span(name, job_id, _context_from(carrier), SpanKind.CONSUMER, **attributes)


def linked_span(name: str, traceparent: str | None, job_id: str, **attributes):
    """A span that starts a NEW trace, linked to the one in `traceparent` (the job's first trace)."""
    links = []
    if traceparent:
        origin = trace.get_current_span(_context_from({"traceparent": traceparent})).get_span_context()
        if origin.is_valid:
            links.append(Link(origin))
    return _span(name, job_id, otel_context.Context(), SpanKind.SERVER, links, **attributes)


def root_span(name: str, job_id: str, **attributes):
    """A span that starts a new trace (a job's first request)."""
    return _span(name, job_id, otel_context.Context(), SpanKind.SERVER, **attributes)
