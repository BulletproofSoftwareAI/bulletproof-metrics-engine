# syntax=docker/dockerfile:1
# Base image pinned by digest (the multi-arch index of python:3.12-slim,
# resolved 2026-10-29), so a build is reproducible and a moved tag cannot
# change it. To refresh, run `docker buildx imagetools inspect python:3.12-slim`,
# copy the top-level Digest here, rebuild, and re-run the image scan
# (see docs/SECURITY-ACCEPTED-RISK.md).
FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159

# Apply every published Debian fix at build time, then upgrade the Python
# packaging tools shipped in the base image. The apt package lists live in
# BuildKit cache mounts, so they never land in an image layer.
RUN --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    --mount=type=cache,target=/var/cache/apt,sharing=locked \
    apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && pip install --no-cache-dir --upgrade pip setuptools wheel

WORKDIR /app

COPY requirements.txt .
# Install the runtime dependencies, then remove the packaging tools. The
# service never runs pip at runtime, and even the newest pip vendors copies of
# urllib3, msgpack and setuptools that carry HIGH CVEs. Shipping it would put
# that code in the image for no benefit.
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m pip uninstall -y pip setuptools wheel

COPY app /app/app

EXPOSE 8086

# EVENT_ROUTER_URL and the router token are run-time settings (see README); the
# image carries neither.
ENV SQLITE_PATH=/data/metrics.sqlite

# Run as a non-root user (CWE-250). Create the data dir the service writes to
# and hand it to the unprivileged user before dropping privileges.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data /app
USER appuser

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8086/health').read()" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8086", "--workers", "1"]
