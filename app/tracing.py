"""Tracing (issue #55): one Langfuse trace per ticket, through OpenTelemetry, as in docs2mcp.

``setup()`` sends spans to Langfuse's OTLP endpoint when ``LANGFUSE_PUBLIC_KEY`` and
``LANGFUSE_SECRET_KEY`` are set (``LANGFUSE_HOST`` defaults to Langfuse Cloud); otherwise
tracing is a no-op and costs nothing.

What a trace holds, and what it never holds:

- **Always:** span names, ticket id, the routing decision, retrieval's entry nodes, each check's
  tool, arguments and result, each model call's model, token counts, latency and finish reason,
  the diagnosis, the approval decision.
- **Only with ``TRACE_CONTENT=1``:** prompts and model replies.
- **Never:** keys or other secrets. ``RedactingExporter`` replaces any configured secret value
  (every ``*_KEY``, ``*_SECRET``, ``*_PASSWORD`` and ``*_TOKEN`` variable, and the database URLs)
  found in an attribute before a span leaves the process; nothing in the code puts one there.
- **No personal fields:** check results lose names, usernames and email addresses; the
  employee id stays. The company is generated, but the rule is the same as for a real one.
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Sequence
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult, SimpleSpanProcessor

SERVICE = "helpdesk-copilot"
MAX_ATTRIBUTE = 4000
PERSONAL_FIELDS = frozenset({"username", "email", "name", "full_name", "display_name", "manager", "phone"})
_SECRET_NAME = re.compile(r"(_KEY|_SECRET|_PASSWORD|_TOKEN|_DB_URL|DATABASE_URL)$")

tracer = trace.get_tracer(SERVICE)


def content_enabled() -> bool:
    return os.environ.get("TRACE_CONTENT") == "1"


def secrets(env: dict[str, str] | None = None) -> list[str]:
    """Every configured secret value worth redacting (long enough not to match ordinary text)."""
    env = os.environ if env is None else env
    return sorted({v for k, v in env.items() if _SECRET_NAME.search(k) and v and len(v) >= 8}, key=len, reverse=True)


def _redact(value: Any, hidden: list[str]) -> Any:
    if isinstance(value, str):
        for s in hidden:
            value = value.replace(s, "[redacted]")
        return value
    if isinstance(value, (list, tuple)):
        return type(value)(_redact(v, hidden) for v in value)
    return value


class RedactingExporter(SpanExporter):
    """Wraps an exporter and removes secret values from every attribute and event before export."""

    def __init__(self, inner: SpanExporter, hidden: list[str] | None = None):
        self.inner = inner
        self.fixed = hidden  # None: read the configured secrets at every export, so a late one is caught too

    @property
    def hidden(self) -> list[str]:
        return secrets() if self.fixed is None else self.fixed

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        hidden = self.hidden
        if not hidden:
            return self.inner.export(spans)
        clean = []
        for s in spans:
            attrs = {k: _redact(v, hidden) for k, v in (s.attributes or {}).items()}
            clean.append(ReadableSpan(
                name=s.name, context=s.context, parent=s.parent, resource=s.resource, attributes=attrs,
                events=[type(e)(e.name, {k: _redact(v, hidden) for k, v in (e.attributes or {}).items()},
                                e.timestamp) for e in s.events],
                links=s.links, kind=s.kind, status=s.status, start_time=s.start_time, end_time=s.end_time,
                instrumentation_scope=s.instrumentation_scope,
            ))
        return self.inner.export(clean)

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


_provider: TracerProvider | None = None


def setup(exporter: SpanExporter | None = None, batch: bool = True) -> TracerProvider | None:
    """Send spans to Langfuse (or to ``exporter``, for tests). Returns None when tracing is off."""
    global _provider
    if exporter is None:
        public, secret = os.environ.get("LANGFUSE_PUBLIC_KEY"), os.environ.get("LANGFUSE_SECRET_KEY")
        if not (public and secret):
            return None
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        host = os.environ.get("LANGFUSE_HOST", "https://cloud.langfuse.com").rstrip("/")
        auth = base64.b64encode(f"{public}:{secret}".encode()).decode()
        exporter = OTLPSpanExporter(endpoint=f"{host}/api/public/otel/v1/traces",
                                    headers={"Authorization": f"Basic {auth}"})
    if _provider is None:
        _provider = TracerProvider(resource=Resource.create({"service.name": SERVICE}))
        trace.set_tracer_provider(_provider)
    processor = BatchSpanProcessor if batch else SimpleSpanProcessor
    _provider.add_span_processor(processor(RedactingExporter(exporter)))
    return _provider


def flush() -> None:
    if _provider is not None:
        _provider.force_flush()


def clean(result: Any) -> Any:
    """A check result without personal fields, for a span."""
    if isinstance(result, dict):
        return {k: clean(v) for k, v in result.items() if k not in PERSONAL_FIELDS}
    if isinstance(result, list):
        return [clean(v) for v in result]
    return result


def as_attr(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return text[:MAX_ATTRIBUTE]


def set_attrs(span, **attrs: Any) -> None:
    for key, value in attrs.items():
        if value is None:
            continue
        if isinstance(value, (bool, int, float, str)):
            span.set_attribute(key, value if not isinstance(value, str) else value[:MAX_ATTRIBUTE])
        else:
            span.set_attribute(key, as_attr(value))


@contextmanager
def span(name: str, **attrs: Any):
    with tracer.start_as_current_span(name) as s:
        set_attrs(s, **attrs)
        yield s


def trace_id() -> str | None:
    """The current trace's id, as Langfuse shows it, or None when tracing is off."""
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None
