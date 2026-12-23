# check=skip=InvalidDefaultArgInFrom
# (No ARG defaults on purpose: versions must come from deploy/versions.env.)
# Build from the repo root:
#   docker build -f sim/Dockerfile --build-arg PYTHON_IMAGE_TAG=... --build-arg UV_VERSION=... .
# Both are pinned in deploy/versions.env (make docker-build passes them); there are no defaults here.
ARG PYTHON_IMAGE_TAG
ARG UV_VERSION

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM python:${PYTHON_IMAGE_TAG}
COPY --from=uv /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

# 1) Dependencies only, from the lockfile (cached until pyproject.toml or uv.lock change)
COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --locked --no-dev --no-install-project

# 2) The project itself (non-editable, so the image does not depend on the source layout)
COPY sim/ sim/
COPY data_api/ data_api/
COPY rapps/ rapps/
COPY scoring/ scoring/
COPY config/ config/
COPY schemas/ schemas/
RUN uv sync --locked --no-dev --no-editable \
    && useradd --uid 10001 --no-create-home sim

USER 10001
# Default: show CLI help; the backfill Job (deploy/helm/sim) passes its own arguments
CMD ["python", "-m", "sim.run", "--help"]
