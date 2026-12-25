# syntax=docker/dockerfile:1.7

FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS python-base

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv


FROM rust:bookworm AS rust-builder
WORKDIR /build
COPY pyproject.toml ./
COPY src ./src
COPY rust ./rust
ENV CARGO_BUILD_JOBS=2 CARGO_PROFILE_RELEASE_STRIP=symbols
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    cargo build --release --locked --manifest-path rust/Cargo.toml

FROM python-base AS builder

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /opt/anvil

# Install dependencies separately so source changes don't invalidate this layer.
COPY pyproject.toml uv.lock ./

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync \
        --locked \
        --no-dev \
        --extra all \
        --no-install-project

# Install Anvil itself after copying the source.
COPY README.md LICENSE-MIT LICENSE-APACHE ./
COPY src ./src

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync \
        --locked \
        --no-dev \
        --extra all \
        --no-editable


FROM python-base AS runtime

ARG VERSION=unknown
ARG REVISION=unknown
ARG CREATED=unknown

LABEL org.opencontainers.image.title="Anvil" \
      org.opencontainers.image.description="Provider-aware cloud task runner" \
      org.opencontainers.image.source="https://github.com/JSChronicles/anvil" \
      org.opencontainers.image.url="https://github.com/JSChronicles/anvil" \
      org.opencontainers.image.documentation="https://opsfoundry.dev/anvil/" \
      org.opencontainers.image.licenses="MIT OR Apache-2.0" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

RUN groupadd --gid 10001 anvil \
    && useradd \
        --uid 10001 \
        --gid anvil \
        --create-home \
        --shell /usr/sbin/nologin \
        anvil \
    && mkdir --parents /workspace \
    && chown anvil:anvil /workspace

COPY --from=builder /opt/anvil/.venv /opt/anvil/.venv
COPY --from=rust-builder /build/rust/target/release/anvil /build/rust/target/release/anvil-rust-engine /opt/anvil/.venv/bin/

ENV ANVIL_PYTHON=/opt/anvil/.venv/bin/python HOME=/home/anvil \
    PATH=/opt/anvil/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER anvil
WORKDIR /workspace

ENTRYPOINT ["anvil"]
