# syntax=docker/dockerfile:1
# Official DEV2.11 amd64 nightly, pinned to its measured manifest digest.
FROM ghcr.io/music-assistant/server:nightly@sha256:fb6bf49271453a3cb15c05ce607fb15b59b1a5218467cfafef49847ba6659eca

ARG BUILD_ARCH=amd64
RUN test "${BUILD_ARCH:-amd64}" = "amd64"

COPY provider-source.tar.gz /tmp/provider-source.tar.gz
COPY extract_provider.py /tmp/extract_provider.py
RUN python3 /tmp/extract_provider.py /tmp/provider-source.tar.gz /app/dev-providers \
    && rm /tmp/provider-source.tar.gz /tmp/extract_provider.py

ENV PYTHONDEVMODE=1
EXPOSE 8095
CMD ["--dev-providers-dir", "/app/dev-providers"]
