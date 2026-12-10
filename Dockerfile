# syntax=docker/dockerfile:1

FROM python:3.13-slim AS build
WORKDIR /src
RUN pip install --no-cache-dir --upgrade pip build
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN python -m build --wheel --outdir /dist

FROM python:3.13-slim
LABEL org.opencontainers.image.title="saldeo-xero-bridge" \
      org.opencontainers.image.description="Sync KSeF invoices from SaldeoSMART to Xero" \
      org.opencontainers.image.source="https://github.com/U4mAzot/saldeo-xero-bridge" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# OS security updates (openssl, zstd, ...) on top of the base image.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /dist/*.whl /tmp/
# Install the app, then drop pip/setuptools (and their vendored libraries such as
# urllib3 and msgpack): the runtime never installs packages, so they are only attack surface.
RUN pip install --no-cache-dir /tmp/*.whl && rm /tmp/*.whl \
    && { pip uninstall -y pip setuptools wheel || true; } \
    && rm -rf /usr/local/lib/python3*/ensurepip /usr/local/bin/pip* \
    && find /usr/local/lib -type d -name "setuptools*" -prune -exec rm -rf {} + \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin bridge \
    && mkdir -p /app/state && chown -R bridge:bridge /app

WORKDIR /app
USER bridge
VOLUME ["/app/state"]

ENTRYPOINT ["saldeo-xero-bridge", "--config", "/app/config.yaml"]
CMD ["sync"]
