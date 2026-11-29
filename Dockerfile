FROM python:3.13-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

ARG UV_DEFAULT_INDEX=https://pypi.org/simple
ENV UV_DEFAULT_INDEX=$UV_DEFAULT_INDEX

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY app ./app
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        findutils \
        git \
        openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/app ./app
COPY providers.yaml ./providers.yaml
COPY docker/skills-entrypoint.sh /usr/local/bin/skills-entrypoint
RUN chmod +x /usr/local/bin/skills-entrypoint

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    SKILLS_REPO=https://github.com/Jiaqin-Lin/agents-skills.git \
    SKILLS_REF=v0.1.0 \
    SKILLS_DIR=./skills \
    SESSIONS_DIR=/sessions

ENTRYPOINT ["skills-entrypoint"]
