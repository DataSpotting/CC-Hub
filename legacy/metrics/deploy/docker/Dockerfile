# CC-CypherMetrics for the home server. Build from the repository root:
#   docker compose -f deploy/docker/compose.yaml build
#
# Runs with a read-only root filesystem: it writes only to /tmp (a tmpfs, for
# the heartbeat file). Bytecode is compiled here because nothing can cache it later.

# The same Python as the posting app, pinned by tag and digest.
ARG PYTHON_IMAGE=python:3.12.15-slim-trixie@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1

FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
# The test tools are for development; the image only runs the app.
COPY requirements.txt /tmp/requirements.txt
RUN grep -v -E '^(pytest|pytest-asyncio)([<>=]|$)' /tmp/requirements.txt > /tmp/runtime.txt \
 && /opt/venv/bin/pip install -r /tmp/runtime.txt

FROM ${PYTHON_IMAGE}

# A fixed uid; compose.yaml runs as it. No host directory is mounted, so
# nothing has to be chowned to it.
ARG APP_UID=10002
RUN groupadd --system --gid ${APP_UID} metrics \
 && useradd --system --uid ${APP_UID} --gid metrics --home-dir /app --no-create-home \
      --shell /usr/sbin/nologin metrics

COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY cypher_metrics ./cypher_metrics
COPY migrations ./migrations
# Run from /app with `python -m`, not pip-installed: migrate.py finds
# migrations/ beside the package, and an installed copy would not have it.
RUN python -m compileall -q /app /opt/venv/lib

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER metrics

# The process touches /tmp/heartbeat every minute; this says the loop is alive,
# not that the last pull worked (that is in the log and reading_run).
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
  CMD ["python", "-m", "cypher_metrics.health"]

CMD ["python", "-m", "cypher_metrics.run"]
