FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/generated:/app/src
WORKDIR /app
COPY services/identity-service/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY packages/api-contracts/proto /app/proto
COPY scripts/generate_protos.py /app/generate_protos.py
RUN python /app/generate_protos.py --proto-root /app/proto --output /app/generated \
    health/v1/health.proto identity/v1/identity.proto
COPY packages/observability/src/farmplan_observability /app/src/farmplan_observability
COPY services/identity-service/src/farmplan_identity /app/src/farmplan_identity
USER nobody
EXPOSE 50051
CMD ["python", "-m", "farmplan_identity.main"]
