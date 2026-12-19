from __future__ import annotations

from functools import lru_cache
from urllib.parse import urlsplit

from opentelemetry import metrics
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource

from dnoscanner.settings import TelemetrySettings


@lru_cache(maxsize=4)
def configure_metrics(settings: TelemetrySettings) -> MeterProvider | None:
    if settings.metrics_endpoint is None:
        return None
    parsed = urlsplit(settings.metrics_endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("OTLP metrics endpoint must be an HTTP(S) URL without credentials")
    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=settings.metrics_endpoint),
        export_interval_millis=settings.export_interval_ms,
    )
    provider = MeterProvider(
        resource=Resource.create({"service.name": settings.service_name}),
        metric_readers=[reader],
    )
    metrics.set_meter_provider(provider)
    return provider
