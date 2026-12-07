# syntax=docker/dockerfile:1
# Property Check application image: web app, sync worker, migrations and backups all run from it.
# Multi-stage: dependencies are built as wheels in a throwaway stage, so the runtime image has no
# compilers, no pip cache and no source checkout. Secrets are never baked in: .dockerignore keeps
# .env and local files out of the build context, and every secret is read at run time.
ARG PYTHON_IMAGE=python:3.13-slim

FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml ./
COPY src ./src
RUN pip wheel --wheel-dir /wheels .

FROM ${PYTHON_IMAGE} AS runtime
ARG RELEASE=local
LABEL org.opencontainers.image.title="property-check" \
      org.opencontainers.image.description="One search across Delhi land ownership and loan registries" \
      org.opencontainers.image.revision="${RELEASE}" \
      org.opencontainers.image.source="https://github.com/shreya28/property-check"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PC_RELEASE=${RELEASE} PC_ARCHIVE_DIR=/app/archives PC_BACKUP_DIR=/app/backups

# Tesseract OCR (Apache-2.0) with Hindi and English, so scanned deeds are read on this server and never
# sent to a third-party OCR service. postgresql-client (pg_dump/pg_restore, major version 17) for backups.
# `apt-get upgrade` picks up Debian security fixes published after the base image was built.
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-hin tesseract-ocr-eng postgresql-client \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --no-create-home --home-dir /app --shell /usr/sbin/nologin app

WORKDIR /app
COPY --from=build /wheels /wheels
# pip is removed once the wheels are installed: nothing installs packages at run time, and pip's vendored
# copies of urllib3, msgpack and setuptools are otherwise flagged by the image scan. ensurepip's bundled
# wheel goes too, so `python -m ensurepip` cannot bring it back.
RUN pip install --no-index --find-links /wheels property-check \
 && rm -rf /wheels \
 && pip uninstall -y pip \
 && rm -rf /usr/local/lib/python3.13/ensurepip/_bundled \
 && python -m compileall -q "$(python -c 'import property_check, os; print(os.path.dirname(property_check.__file__))')"
COPY alembic.ini ./
COPY migrations ./migrations
COPY config ./config
# Synthetic demo data only (staging and development). Production loads authorised source data from a
# mounted volume and refuses to start pointed at data/demo.
COPY data ./data
RUN python -m compileall -q migrations \
 && mkdir -p /app/archives /app/backups \
 && chown app:app /app/archives /app/backups \
 && chmod 700 /app/archives /app/backups

USER 10001:10001
EXPOSE 8000
# Liveness only (no database call): see /readyz for readiness.
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=5 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]
# Migrations run in their own one-off container (the `migrate` service / deploy script), never on app start,
# so several app containers can start at once and a failed migration never leaves a half-started app.
CMD ["property-check", "serve", "--host", "0.0.0.0", "--port", "8000"]
