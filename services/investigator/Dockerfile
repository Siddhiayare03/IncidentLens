# Small official Python image (Debian-based, without extra tools).
FROM python:3.12-slim

# Don't write .pyc files, and print logs immediately (no buffering).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LANGSMITH_TRACING=false

# LANGSMITH_TRACING=false: LangGraph can send run traces to LangSmith (a hosted service).
# Never: incident data stays in the cluster. Our own traces go to Tempo (OpenTelemetry).

WORKDIR /app

# Install dependencies first so Docker can reuse this layer when only code changes.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app

# Run as a normal user, not root.
RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 8005

# --no-access-log: app/middleware.py writes our own access log (without probe noise).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--no-access-log", "--port", "8005"]
