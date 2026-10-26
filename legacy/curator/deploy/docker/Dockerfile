# The news curator for the home server. Build from the repository root:
#   docker compose -f deploy/docker/compose.yaml build
# See deploy/docker/README.md.
FROM python:3.12-slim-bookworm

# No .pyc files (the root file system is read-only), logs straight out, and a
# HOME on the tmpfs for anything that insists on one.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp

WORKDIR /app

# The test tools are for development; the image only runs the app.
COPY requirements.txt ./
RUN grep -v -E '^(pytest|pytest-asyncio)([<>=]|$)' requirements.txt > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY curator ./curator

# Its own user, the owner of /srv/data/curator on the host (see README).
RUN groupadd --system --gid 10001 curator \
    && useradd --system --uid 10001 --gid 10001 --home-dir /tmp --no-create-home --shell /usr/sbin/nologin curator \
    && mkdir /data && chown 10001:10001 /data

USER 10001:10001

# Everything the app writes goes in /data: the database, photos, rating files
# and the backup made before a column is dropped. compose.yaml sets these too.
ENV CURATOR_DATA_DIR=/data \
    CURATOR_DB_PATH=/data/curator.db \
    CURATOR_HOST=0.0.0.0 \
    CURATOR_PORT=8001

EXPOSE 8001

# /healthz needs no login and says only "ok"; 127.0.0.1 passes the host check.
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/healthz', timeout=5)"]

CMD ["python", "-m", "curator", "serve"]
