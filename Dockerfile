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

COPY --from=build /dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl && rm /tmp/*.whl \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin bridge \
    && mkdir -p /app/state && chown -R bridge:bridge /app

WORKDIR /app
USER bridge
VOLUME ["/app/state"]

ENTRYPOINT ["saldeo-xero-bridge", "--config", "/app/config.yaml"]
CMD ["sync"]
