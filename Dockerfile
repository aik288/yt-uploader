# Production server image for yt-uploader.
# Built by Portainer/Docker Compose (build: in docker-compose.yml) or manually:
#   docker build -t yt-uploader .
# The default (final) stage is `production`. `--target test` builds the test image.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:139b4d7d7a59d354cc889099e972f4b3e1652b71ee03209024e74c76660d8ac7

FROM ${PYTHON_IMAGE} AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp

RUN groupadd --gid 10001 yt \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin yt \
    && mkdir -p /app \
    && chown root:root /app

WORKDIR /app


FROM base AS deps

COPY server/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --requirement /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt


# ---------------------------------------------------------------- test target
FROM deps AS test

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY server/requirements-test.txt /tmp/requirements-test.txt
RUN pip install --no-cache-dir --requirement /tmp/requirements-test.txt \
    && rm -f /tmp/requirements-test.txt

COPY cli /app/cli
COPY server /app/server
COPY tests /app/tests
COPY scripts /app/scripts
COPY pytest.ini Dockerfile docker-compose.yml .gitignore .dockerignore /app/

RUN pip install --no-cache-dir --no-deps /app/cli

ENV PYTHONPATH=/app/server:/app/cli \
    DATA_DIR=/data \
    LISTEN_HOST=127.0.0.1 \
    LISTEN_PORT=8765 \
    PORT=8765 \
    YT_UPLOADER_IN_CONTAINER=1

USER 10001:10001
CMD ["python", "-m", "pytest", "-q"]


# ------------------------------------------------------------ production image
FROM deps AS production

COPY server/yt_uploader_server /app/yt_uploader_server
COPY server/healthcheck.py /app/healthcheck.py

ENV PYTHONPATH=/app \
    DATA_DIR=/data \
    LISTEN_HOST=0.0.0.0 \
    LISTEN_PORT=8765 \
    PORT=8765

USER 10001:10001
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "/app/healthcheck.py"]

ENTRYPOINT ["python", "-m", "yt_uploader_server.main"]
