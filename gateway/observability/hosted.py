"""Export completed chat traces and per-worker counters from short-lived functions."""
import asyncio
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit

import httpx
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from prometheus_client import generate_latest

from gateway.observability.logging import log_event


class HostedTelemetry(SpanExporter):
    def __init__(self, url: str, token: str):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise ValueError("MONITORING_URL must be an HTTPS origin")
        self.url = url.rstrip("/")
        self.token = token.strip()
        self.worker = secrets.token_hex(8)
        self.pending = ContextVar("chat_spans", default=None)

    @contextmanager
    def capture(self):
        spans = []
        previous = self.pending.set(spans)
        try:
            yield spans
        finally:
            self.pending.reset(previous)

    def export(self, spans):
        current = self.pending.get()
        if current is not None:
            current.extend(spans)
        return SpanExportResult.SUCCESS

    def snapshot(self):
        # A process restart resets its counters. Separate series let Prometheus
        # compute rates across concurrent workers without spurious resets.
        worker = f'worker="{self.worker}"'.encode()
        lines = []
        for line in generate_latest().splitlines():
            if not line.startswith(b"gateway_"):
                continue
            name, value = line.split(b" ", 1)
            if b"{" in name:
                line = line.replace(b"{", b"{" + worker + b",", 1)
            else:
                line = name + b"{" + worker + b"} " + value
            lines.append(line)
        return b"\n".join(lines) + b"\n"

    async def publish(self, spans):
        try:
            headers = {"Authorization": f"Bearer {self.token}", "X-Worker": self.worker}
            async with httpx.AsyncClient(base_url=self.url, headers=headers, timeout=4) as client:
                async def send(path, data, mime):
                    r = await client.post(path, content=data, headers={"Content-Type": mime})
                    r.raise_for_status()

                requests = [send("/snapshot", self.snapshot(), "text/plain")]
                if spans:
                    trace = encode_spans(spans)
                    # Omit HTTP metadata, client addresses, exception messages
                    # and any caller-provided attributes from hosted traces.
                    for resource in trace.resource_spans:
                        for group in resource.scope_spans:
                            for span in group.spans:
                                attrs = [a for a in span.attributes if a.key.startswith(("gateway.", "gen_ai."))]
                                del span.attributes[:]
                                span.attributes.extend(attrs)
                                del span.events[:]
                                span.status.message = ""
                    requests.append(send("/v1/traces", trace.SerializeToString(), "application/x-protobuf"))
                results = await asyncio.gather(*requests, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        log_event("telemetry_failed", reason=type(result).__name__)
        except Exception as exc:
            # Monitoring must not turn a completed provider call into an error.
            log_event("telemetry_failed", reason=type(exc).__name__)
