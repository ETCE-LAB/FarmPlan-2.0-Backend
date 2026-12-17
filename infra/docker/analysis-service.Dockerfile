FROM python:3.12-slim

# One image for the gRPC server and the weather archive worker.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/generated:/app/src
WORKDIR /app
COPY services/analysis-service/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY packages/api-contracts/proto /app/proto
COPY scripts/generate_protos.py /app/generate_protos.py
RUN python /app/generate_protos.py --proto-root /app/proto --output /app/generated \
    health/v1/health.proto analysis/v1/analysis.proto
COPY packages/observability/src/farmplan_observability /app/src/farmplan_observability
COPY services/analysis-service/src/farmplan_analysis /app/src/farmplan_analysis
USER nobody
EXPOSE 50051
CMD ["python", "-m", "farmplan_analysis.main"]
