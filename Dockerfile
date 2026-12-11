# tools-gateway image: Python only. uv is used to build the venv and is not in the final image.
# Built and pushed by .github/workflows/ci.yml (linux/amd64, linux/arm64).
FROM ghcr.io/astral-sh/uv:0.13.14 AS uv

FROM python:3.15.2-slim-bookworm AS build
COPY --from=uv /uv /usr/local/bin/
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY gateway ./gateway
RUN uv sync --locked --no-dev --no-editable

FROM python:3.15.2-slim-bookworm
# Debian security fixes that are newer than the base image. pip is not needed at runtime (the venv
# comes from the build stage) and its vendored packages (certifi, urllib3, ...) lag behind: removed.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
 && rm -rf /usr/local/bin/pip* /usr/local/lib/python3.*/site-packages/pip* \
           /usr/local/lib/python3.*/ensurepip
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY catalog ./catalog
# Never root: runs as 1000:1000 unless compose sets the host user (`user:`); everything writable lives in /data
# (gateway.db: users, connections, encrypted secrets, audit log).
ENV PATH=/app/.venv/bin:$PATH \
    GATEWAY_DATA=/data \
    GATEWAY_CATALOG=/app/catalog \
    PYTHONUNBUFFERED=1 \
    FASTMCP_SHOW_SERVER_BANNER=false \
    FASTMCP_CHECK_FOR_UPDATES=off
EXPOSE 3050
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3050/health/live', timeout=4)"
USER 1000:1000
ENTRYPOINT ["gateway"]
CMD ["serve"]
