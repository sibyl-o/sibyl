# =============================================================================
# Sibyl — Multi-stage Docker build
# Stage 1: Python dependencies (uv)
# Stage 2: R packages (nfl domain)
# Stage 3: Slim runtime
# =============================================================================

# ---------------------------------------------------------------------------
# Stage 1: Python builder — install all Python deps via uv
# ---------------------------------------------------------------------------
FROM python:3.11-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

# Install build deps for binary wheels (psycopg2, numpy, etc.)
RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc libpq-dev && \
    rm -rf /var/lib/apt/lists/*

# Dependency layer (cached unless pyproject.toml or uv.lock change)
# README.md required by hatchling metadata validation
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --extra nfl --no-install-project

# Source layer
COPY src/ src/
RUN uv sync --frozen --extra nfl

# ---------------------------------------------------------------------------
# Stage 2: R builder — compile R packages for NFL ingestion
# ---------------------------------------------------------------------------
FROM python:3.11-slim AS r-builder

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        r-base-core \
        libpq-dev \
        libssl-dev \
        libcurl4-openssl-dev \
        libxml2-dev \
        pkg-config \
        make \
        g++ \
        gfortran \
        libblas-dev \
        liblapack-dev && \
    rm -rf /var/lib/apt/lists/*

# Install R packages (this is slow — ~10 min — but cached in its own layer)
RUN R -e " \
    install.packages(c('DBI', 'RPostgres', 'dplyr', 'dbplyr', 'tidyr', 'purrr', 'lubridate'), \
                     repos='https://cloud.r-project.org', Ncpus=4); \
    install.packages(c('nflreadr', 'nflfastR'), \
                     repos='https://cloud.r-project.org', Ncpus=4) \
"

# ---------------------------------------------------------------------------
# Stage 3: Runtime — slim image with only what's needed to run
# ---------------------------------------------------------------------------
FROM python:3.11-slim AS runtime

LABEL maintainer="dro"
LABEL description="Sibyl — prediction market trading system"

# Runtime system libraries
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        libpq5 \
        libgomp1 \
        libcurl4 \
        libxml2 \
        libssl3 \
        r-base-core \
        postgresql-client && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python venv from builder
COPY --from=builder /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
ENV VIRTUAL_ENV="/app/.venv"

# R site-library from r-builder
COPY --from=r-builder /usr/local/lib/R/site-library /usr/local/lib/R/site-library

# Application source
COPY src/ src/

# Baked-in models
COPY models/nfl_v4/ models/nfl_v4/
COPY models/crypto_v5/ models/crypto_v5/
COPY models/registry.json models/registry.json

# R ingestion scripts (for `sibyl ingest` commands)
# Already included via src/ copy above

# Entrypoint
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Volumes for mutable state (mounted at runtime)
VOLUME ["/app/data", "/app/logs", "/app/state", "/app/config"]

ENTRYPOINT ["/entrypoint.sh"]
CMD ["run", "--config", "/app/config/config.toml"]
