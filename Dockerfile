FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv

FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS python-base
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN groupadd --gid 10001 sentinel && useradd --uid 10001 --gid sentinel --no-create-home sentinel \
    && install -d -m 0750 -o sentinel -g sentinel /var/lib/sentinel \
    && install -m 0600 -o sentinel -g sentinel /dev/null /var/lib/sentinel/worker.lock

FROM python-base AS dependency-tool
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never

FROM dependency-tool AS locked-dependencies
COPY pyproject.toml uv.lock ./

FROM locked-dependencies AS runtime-dependencies
RUN uv sync --locked --no-dev --no-install-project

FROM locked-dependencies AS test-dependencies
RUN uv sync --locked --no-install-project

FROM python-base AS application
ENV PATH="/app/.venv/bin:${PATH}"
COPY sentinel/ ./sentinel/
COPY sql/ ./sql/
USER sentinel

FROM application AS test
COPY --from=test-dependencies /app/.venv ./.venv/
COPY pyproject.toml ./
COPY tests/ ./tests/
CMD ["python", "-m", "pytest", "-q"]

FROM application AS runtime
COPY --from=runtime-dependencies /app/.venv ./.venv/
CMD ["python", "-m", "sentinel.setup_db"]
