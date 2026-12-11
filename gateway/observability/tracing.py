"""OpenTelemetry tracing.

Spans follow the request: authenticate -> provider selection -> rate limit check ->
budget check -> one llm_call span per attempt -> response processing / delivery.
Attribute names follow the OpenTelemetry GenAI conventions where they exist (gen_ai.*).

Traces are exported over OTLP to OTEL_EXPORTER_OTLP_ENDPOINT (Jaeger in docker-compose).
With no endpoint set, spans are still created (cheap) but not exported.
"""
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter

SERVICE_NAME = "llm-gateway"


def setup_tracing(otlp_endpoint: str, version: str, exporter: SpanExporter | None = None) -> TracerProvider:
    """Build a tracer provider for this app. `exporter` is for tests (in-memory)."""
    provider = TracerProvider(resource=Resource.create({"service.name": SERVICE_NAME, "service.version": version}))
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    elif otlp_endpoint:
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint, insecure=True)))
    return provider


def noop_tracer() -> trace.Tracer:
    return trace.NoOpTracer()


def usage_attributes(input_tokens: int, output_tokens: int, cost_usd: float | None = None) -> dict:
    attrs = {"gen_ai.usage.input_tokens": input_tokens, "gen_ai.usage.output_tokens": output_tokens}
    if cost_usd is not None:
        attrs["gateway.cost_usd"] = cost_usd
    return attrs
