# syntax=docker/dockerfile:1
#
# Built by .github/workflows/addon.yml with the repository root as the build
# context, so the source in src/ can be copied in. Home Assistant never builds
# this: config.yaml names the published image. To build it by hand, from the
# repository root:
#
#   docker build -f addon/Dockerfile .
ARG BUILD_FROM=ghcr.io/hassio-addons/debian-base:9.4.0
FROM ${BUILD_FROM}

ARG BUILD_ARCH=aarch64
ARG BUILD_VERSION=0.0.0.dev0

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Prepend to PATH, never replace it: the base image's own services need
# /usr/sbin (see rssignal's Dockerfile for the story).
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        python3 \
        python3-venv \
    && rm -rf /var/lib/apt/lists/*

# In a venv of its own, from this checkout. There is no .git in the context
# (see .dockerignore), so setuptools-scm is told the version.
COPY pyproject.toml README.md LICENSE /tmp/claude-signal/
COPY src /tmp/claude-signal/src
RUN set -eux; \
    python3 -m venv /opt/venv; \
    /opt/venv/bin/pip install --no-cache-dir --upgrade pip; \
    SETUPTOOLS_SCM_PRETEND_VERSION="${BUILD_VERSION}" \
        /opt/venv/bin/pip install --no-cache-dir "/tmp/claude-signal"; \
    rm -rf /tmp/claude-signal; \
    claude-signal --help > /dev/null

COPY addon/rootfs /

RUN chmod +x \
    /etc/s6-overlay/s6-rc.d/claude-signal/run \
    /etc/s6-overlay/s6-rc.d/claude-signal/finish

LABEL \
    io.hass.name="Claude in Signal" \
    io.hass.description="Talk with Claude in a Signal group, through rssignal" \
    io.hass.type="addon" \
    io.hass.arch="${BUILD_ARCH}" \
    io.hass.version="${BUILD_VERSION}" \
    org.opencontainers.image.source="https://github.com/bertcoerver/claude-signal"
