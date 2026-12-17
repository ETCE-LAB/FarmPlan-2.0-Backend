FROM python:3.12-slim

# One image for the gRPC server, the job worker and admin/import processes
# (Twelve-Factor V/XII). Datasets are mounted read-only at runtime, never copied in.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/generated:/app/src
WORKDIR /app
COPY services/catalog-service/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY packages/api-contracts/proto /app/proto
COPY scripts/generate_protos.py /app/generate_protos.py
RUN python /app/generate_protos.py --proto-root /app/proto --output /app/generated \
    health/v1/health.proto catalog/v1/catalog.proto
COPY packages/observability/src/farmplan_observability /app/src/farmplan_observability
COPY services/catalog-service/src/farmplan_catalog /app/src/farmplan_catalog
# Writable upload area (CATALOG_UPLOAD_ROOT); a fresh named volume inherits this ownership.
RUN mkdir -p /uploads && chown nobody /uploads && chmod 750 /uploads
USER nobody
EXPOSE 50051 9102
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=5 \
    CMD ["python", "-c", "import grpc; from grpc_health.v1 import health_pb2, health_pb2_grpc; c = grpc.insecure_channel('127.0.0.1:50051'); r = health_pb2_grpc.HealthStub(c).Check(health_pb2.HealthCheckRequest(service='farmplan.catalog.v1.CatalogService'), timeout=2); raise SystemExit(0 if r.status == 1 else 1)"]
CMD ["python", "-m", "farmplan_catalog.main"]
