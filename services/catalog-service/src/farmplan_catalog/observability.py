"""Structured JSON logging to stdout and Prometheus metrics (Twelve-Factor XI).

Metric labels are restricted to low-cardinality values (method, status code, query
name, job kind/stage). Logs never contain secrets, tokens, raw payloads or personal
data such as e-mail addresses or coordinates.
"""
from __future__ import annotations

import json
import logging
import sys
import time
from datetime import datetime, timezone

from prometheus_client import Counter, Gauge, Histogram, start_http_server

SERVICE = "catalog-service"

GRPC_LATENCY = Histogram("catalog_grpc_request_seconds", "gRPC request latency", ["method", "code"],
                         buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30))
GRPC_REQUESTS = Counter("catalog_grpc_requests_total", "gRPC requests", ["method", "code"])
DB_LATENCY = Histogram("catalog_db_query_seconds", "Database query latency", ["query"],
                       buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 60))
SEARCH_LATENCY = Histogram("catalog_search_seconds", "Plant search latency", ["mode"],
                           buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5))
POOL_SIZE = Gauge("catalog_db_pool_connections", "Database pool connections", ["state"])
ACTIVE_VERSION = Gauge("catalog_active_version_sequence", "Latest published catalog version sequence")
CATALOG_PLANTS = Gauge("catalog_published_plants", "Plants in the latest published catalog version")
INDEX_BYTES = Gauge("catalog_plant_version_bytes", "Size of the gold table including indexes")
READY = Gauge("catalog_ready", "1 when the service is ready to serve requests")
IMPORT_RECORDS = Counter("catalog_import_records_total", "Import records processed", ["stage", "outcome"])
IMPORT_THROUGHPUT = Gauge("catalog_import_records_per_second", "Import throughput of the running stage", ["stage"])
IMPORT_MISSING = Counter("catalog_import_missing_properties_total", "Registry properties without a value per imported plant")
DATASET_BYTES = Gauge("catalog_dataset_bytes", "Size of the dataset being processed")
JOB_DURATION = Histogram("catalog_job_seconds", "Catalog job duration", ["kind", "status"],
                         buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200, 3600, 7200))
REINDEX_DURATION = Histogram("catalog_reindex_seconds", "Reindex duration", ["mode"],
                             buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200, 3600))
JOBS_ACTIVE = Gauge("catalog_jobs_running", "Jobs currently executed by this process")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat().replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "service": SERVICE,
            "logger": record.name,
            "event": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            entry.update({k: v for k, v in fields.items() if k not in entry})
        if record.exc_info:
            entry["error_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
        return json.dumps(entry, default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # asyncpg/grpc internals stay at warning to avoid leaking query parameters.
    for noisy in ("asyncio", "grpc"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def log(logger: logging.Logger, level: int, event: str, **fields) -> None:
    logger.log(level, event, extra={"fields": fields})


def start_metrics(port: int) -> None:
    if port:
        start_http_server(port)


class Timer:
    def __init__(self):
        self.start = time.perf_counter()

    @property
    def elapsed(self) -> float:
        return time.perf_counter() - self.start
