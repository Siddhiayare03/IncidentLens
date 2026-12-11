# Small official Python image (Debian-based, without extra tools), pinned by digest so every
# build starts from exactly the same base. Updating it: docs/ci-cd.md, "The base image".
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# Install Debian's security fixes that are newer than the base image (CI fails on fixable
# HIGH/CRITICAL findings). The package lists are deleted again to keep the image small.
# CI sets SECURITY_UPDATES to the current week (e.g. 2026-W50): a new value rebuilds this
# layer, so the build cache can't keep old packages for more than a week.
ARG SECURITY_UPDATES=local
RUN echo "security updates: ${SECURITY_UPDATES}" && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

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
