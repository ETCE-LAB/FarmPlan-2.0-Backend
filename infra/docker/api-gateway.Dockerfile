FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/generated:/app/src
WORKDIR /app
COPY services/api-gateway/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY packages/api-contracts/proto /app/proto
COPY scripts/generate_protos.py /app/generate_protos.py
RUN python /app/generate_protos.py --proto-root /app/proto --output /app/generated \
    health/v1/health.proto identity/v1/identity.proto farm/v1/farm.proto catalog/v1/catalog.proto
COPY packages/observability/src/farmplan_observability /app/src/farmplan_observability
COPY services/api-gateway/src/farmplan_gateway /app/src/farmplan_gateway
USER nobody
EXPOSE 8000
CMD ["uvicorn", "farmplan_gateway.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
