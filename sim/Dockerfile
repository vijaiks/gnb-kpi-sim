# Build from the repo root: docker build -f sim/Dockerfile --build-arg PYTHON_IMAGE_TAG=... .
# PYTHON_IMAGE_TAG is pinned in deploy/versions.env; there is deliberately no default here.
ARG PYTHON_IMAGE_TAG
FROM python:${PYTHON_IMAGE_TAG}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY sim/ sim/
COPY config/ config/
COPY schemas/ schemas/
RUN pip install . && useradd --uid 10001 --no-create-home sim

USER 10001
# Placeholder until Phase 1 adds sim.run
CMD ["python", "-c", "import sim; print('sim', sim.__version__)"]
