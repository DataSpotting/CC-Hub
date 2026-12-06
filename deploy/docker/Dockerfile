# CC-Hub (posting, the curator and metrics in one process), for deploy/docker/compose.yaml.
# Build from the repository root:
#   docker build -f deploy/docker/Dockerfile -t cc-hub .
#
# Made to run with a read-only root filesystem: the app writes only under MEDIA_ROOT and
# CURATOR_DATA_DIR (volumes) and /tmp (a tmpfs, where python-multipart spools large uploads).
# Nothing writes bytecode at run time -- it is compiled here instead.

# Pinned by tag and digest: a rebuild months from now gets the same Python.
ARG PYTHON_IMAGE=python:3.12.15-slim-trixie@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1

FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
COPY requirements.txt /tmp/requirements.txt
RUN /opt/venv/bin/pip install -r /tmp/requirements.txt

FROM ${PYTHON_IMAGE}

# fonts-dejavu-core is the system fallback behind the vendored card font
# (hub/posting/static/fonts). Without any TrueType font the cards drop to Pillow's bitmap
# face, which cannot scale, and the autofit stops working.
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

# A fixed uid, so the host's data directories can be chowned to it ahead of the first
# start (deploy/docker/README.md). Changing it means re-chowning.
ARG APP_UID=10001
RUN groupadd --system --gid ${APP_UID} app \
 && useradd --system --uid ${APP_UID} --gid app --home-dir /app --no-create-home \
      --shell /usr/sbin/nologin app

COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY hub ./hub
COPY scripts ./scripts
COPY migrations ./migrations
COPY alembic.ini pyproject.toml ./

# Compiled now because a read-only root cannot cache it later.
RUN python -m compileall -q /app /opt/venv/lib

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MEDIA_ROOT=/data/media \
    CURATOR_DATA_DIR=/data/curator

USER app
EXPOSE 8080

# /health answers without the database, so this says the process serves, not that
# PostgreSQL is up -- compose orders the start on PostgreSQL's own healthcheck.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4)"]

# One worker, always: the schedulers live in-process (see CLAUDE.md). The address uvicorn
# trusts for X-Forwarded-For is nginx's fixed IP, supplied by compose as
# FORWARDED_ALLOW_IPS; with it unset uvicorn trusts only 127.0.0.1.
CMD ["uvicorn", "hub.main:app", "--host", "0.0.0.0", "--port", "8080", \
     "--workers", "1", "--proxy-headers"]
