"""OpenTelemetry → Jaeger (OTLP/HTTP). Все этапы одного запроса — дочерние спаны одного trace_id.

Секреты в трассы не попадают: токены не пишутся в атрибуты, а снимки контекста проходят redact().
"""
from __future__ import annotations

import json
import os
import re

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_-]{8,}|Bearer\s+\S+|tok_[A-Za-z0-9_-]{6,})")
_configured = False


def setup(service_name: str = "nimbus-agent"):
    """Настраивает экспорт трасс в Jaeger (один раз на процесс)."""
    global _configured
    if _configured:
        return
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _configured = True


def tracer():
    """Трейсер приложения."""
    return trace.get_tracer("nimbus-agent")


def redact(obj):
    """Обезличивание снимка: убираем всё, похожее на токен/ключ. Текст сообщений сохраняется,
    иначе по трассе нельзя понять ошибку ответа [ASSIGNMENT §6]."""
    if isinstance(obj, str):
        return _SECRET_RE.sub("[REDACTED]", obj)
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    if isinstance(obj, dict):
        return {k: ("[REDACTED]" if k.lower() in ("authorization", "api_key", "token") else redact(v))
                for k, v in obj.items()}
    return obj


def attr_json(obj, limit: int = 8000) -> str:
    """Обезличенный JSON для атрибута спана, с ограничением длины."""
    s = json.dumps(redact(obj), ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + "…[truncated]"


def current_trace_id() -> str | None:
    """trace_id текущего спана."""
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None
